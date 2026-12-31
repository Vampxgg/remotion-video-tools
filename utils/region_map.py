# -*- coding: utf-8 -*-
"""全量城市地域映射表运行时加载器。

读取 static/regions/region_map.json（由 scripts/build_region_map.py 离线生成），
对外提供按城市名解析 province / BOSS 城市编码 / 智联 cityId 的查询。

- 进程内只加载一次（lru_cache）。
- 文件缺失或解析失败时回退到内置 25 城种子，保证服务可用。
- 只接受字典别名和安全的市名变体，省份冲突不降级。
"""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from utils.logger import setup_module_logger
from utils.region_labels import district_table, index_cities
from utils.settings import settings as _settings

logger = setup_module_logger(__name__, "logs/jobs/region_search.log")

_REGION_FILE = Path(_settings.static_dir_abs) / "regions" / "region_map.json"

# 文件缺失时的兜底种子：city -> (province, boss_code, zhilian_id)
_SEED: Dict[str, Tuple[Optional[str], Optional[int], Optional[str]]] = {
    "全国": (None, 100010000, None),
    "北京": ("北京", 101010100, "530"),
    "上海": ("上海", 101020100, None),
    "天津": ("天津", 101030100, None),
    "重庆": ("重庆", 101040100, None),
    "广州": ("广东", 101280100, None),
    "深圳": ("广东", 101280600, "765"),
    "佛山": ("广东", 101280800, None),
    "东莞": ("广东", 101281600, None),
    "杭州": ("浙江", 101210100, "653"),
    "宁波": ("浙江", 101210400, None),
    "西安": ("陕西", 101110100, None),
    "苏州": ("江苏", 101190400, None),
    "南京": ("江苏", 101190100, None),
    "武汉": ("湖北", 101200100, None),
    "厦门": ("福建", 101230200, "682"),
    "福州": ("福建", 101230100, None),
    "长沙": ("湖南", 101250100, None),
    "成都": ("四川", 101270100, None),
    "郑州": ("河南", 101180100, None),
    "合肥": ("安徽", 101220100, None),
    "济南": ("山东", 101120100, None),
    "青岛": ("山东", 101120200, None),
    "昆明": ("云南", 101290100, None),
    "南昌": ("江西", 101240100, None),
    "石家庄": ("河北", 101090100, None),
}


@lru_cache(maxsize=1)
def _load() -> Dict[str, Dict[str, Any]]:
    """加载并返回 city -> {province, boss_code, zhilian_id}。"""
    try:
        raw = json.loads(_REGION_FILE.read_text(encoding="utf-8"))
        cities = raw.get("cities") or {}
        if cities:
            logger.info(
                "[region_map] 已加载 %s 城市 (%s)",
                len(cities),
                _REGION_FILE,
            )
            return index_cities(cities)
        logger.warning("[region_map] %s 无 cities 字段，回退种子", _REGION_FILE)
    except FileNotFoundError:
        logger.warning("[region_map] 未找到 %s，回退内置种子", _REGION_FILE)
    except Exception as exc:
        logger.warning("[region_map] 加载 %s 失败(%s)，回退种子", _REGION_FILE, exc)

    return index_cities({
        name: {"province": prov, "boss_code": boss, "zhilian_id": zhi, "seed": True}
        for name, (prov, boss, zhi) in _SEED.items()
    })


def normalize_province(province: str) -> str:
    return re.sub(r"(?:(?:维吾尔|回族|壮族)?自治区|特别行政区|省|市)$", "", province.strip())


def _lookup(city: Optional[str], province: Optional[str] = None) -> Optional[Dict[str, Any]]:
    info = _load().get((city or "").strip())
    if info and province and info.get("province") and normalize_province(province) != info["province"]:
        return None
    return info


def canonical_city(city: Optional[str], province: Optional[str] = None) -> Optional[str]:
    info = _lookup(city, province)
    return info["canonical"] if info else None


def city_labels(city: str) -> list[str]:
    info = _lookup(city)
    return list(info["labels"]) if info else []


def district_options(city: str, platform: str, by_city: dict) -> dict:
    return district_table(city, platform, by_city, _lookup(city))


def province_for_city(city: Optional[str], province: Optional[str] = None) -> Optional[str]:
    info = _lookup(city, province)
    return info.get("province") if info else None


def boss_code_for_city(city: Optional[str], province: Optional[str] = None) -> Optional[int]:
    info = _lookup(city, province)
    code = info.get("boss_code") if info else None
    return int(code) if code is not None else None


def has_city_record(city: str) -> bool:
    """种子只有部分平台编码，缺码仍允许走原有动态查询。"""
    info = _lookup(city)
    return bool(info and not info.get("seed"))


def zhilian_id_for_city(city: Optional[str], province: Optional[str] = None) -> Optional[str]:
    info = _lookup(city, province)
    zid = info.get("zhilian_id") if info else None
    return str(zid) if zid is not None else None


def city_for_boss_code(code: int) -> Optional[str]:
    """从同一份城市表反查公开搜索页的城市标签。"""
    for info in _load().values():
        if info.get("boss_code") is not None and str(info["boss_code"]) == str(code):
            return info.get("boss_name", info["canonical"]).removesuffix("市")
    return None


def city_for_zhilian_id(code: str) -> Optional[str]:
    for info in _load().values():
        if info.get("zhilian_id") is not None and str(info["zhilian_id"]) == str(code):
            return info.get("zhilian_name", info["canonical"])
    return None
