"""Offline checks against the two source vocabularies in the bundled region snapshot."""

import json
from pathlib import Path

import pytest

from scripts import build_region_map as builder
from services.boss_ocr.mapping import check_fields, query
from services.boss_ocr.schema import Halt
from services.zhaopin_client import BrowserPool
from utils import boss_filters, region_map, zhilian_filters

SNAPSHOT = json.loads(
    (Path(__file__).parents[1] / "static/regions/region_map.json").read_text(encoding="utf-8")
)
CITIES = SNAPSHOT["cities"]


def test_national_coverage_and_rebuild():
    boss, zhilian = builder._split_sources(CITIES)
    assert len(boss) == len({c["boss_code"] for c in boss.values()}) == 373
    assert len(zhilian) == len({c["zhilian_id"] for c in zhilian.values()}) == 468
    assert builder._merge(boss, zhilian) == CITIES
    assert len(SNAPSHOT["provinces"]) == 34
    assert len(CITIES) == 472
    dual = [c for c in CITIES.values() if c["boss_code"] and c["zhilian_id"]]
    assert len(dual) == 369
    assert sum(c.get("boss_name") != c.get("zhilian_name") for c in dual) == 54
    assert sum(c["province"] in builder.MUNICIPALITIES and not c["boss_code"]
               for c in CITIES.values()) == 93
    xinjiang = [c for c in CITIES.values() if c["province"] == "新疆"]
    assert len(xinjiang) == 26
    assert all(c in dual for c in xinjiang)


@pytest.mark.parametrize("name", sorted(CITIES))
def test_all_source_names_round_trip(name):
    info = CITIES[name]
    province, boss, zhi = info["province"], info["boss_code"], info["zhilian_id"]
    for label in [name, *info.get("aliases", [])]:
        assert region_map.province_for_city(label) == province
        assert region_map.boss_code_for_city(label, province) == boss
        assert region_map.zhilian_id_for_city(label, province) == zhi
        if boss:
            assert region_map.boss_code_for_city(region_map.city_for_boss_code(boss)) == boss
        if zhi:
            assert region_map.zhilian_id_for_city(BrowserPool()._resolve_city_name(zhi)) == zhi


@pytest.mark.parametrize("short,full,boss,zhi", [
    ("昌吉", "昌吉回族自治州", 101130300, "894"),
    ("伊犁", "伊犁哈萨克自治州", 101130600, "901"),
    ("阿克苏", "阿克苏地区", 101131000, "897"),
    ("石河子", "石河子市", 101131600, "10061"),
    ("北屯", "北屯市", 101132100, "932"),
    ("白杨", "白杨市", 101132700, "659012"),
])
def test_xinjiang_names(short, full, boss, zhi):
    for label in [short, full]:
        assert region_map.boss_code_for_city(label, "新疆维吾尔自治区") == boss
        assert region_map.zhilian_id_for_city(label, "新疆") == zhi
        check_fields({"city": label}, region_map.city_for_boss_code(boss), {})
        assert label in query("化验员", boss, {})["city_labels"]


@pytest.mark.parametrize("province,boss_name,zhi_name,boss_code,zhi_id", [
    ("海南", "乐东黎族自治县", "乐东", 101311600, "10196"),
    ("海南", "保亭黎族苗族自治县", "保亭", 101311800, "10193"),
    ("海南", "昌江黎族自治县", "昌江", 101311500, "10195"),
    ("海南", "琼中黎族苗族自治县", "琼中", 101311900, "10192"),
    ("海南", "白沙黎族自治县", "白沙", 101311400, "10194"),
    ("海南", "陵水黎族自治县", "陵水", 101311700, "10197"),
    ("湖北", "神农架", "神农架林区", 101201700, "10179"),
    ("青海", "海南藏族自治州", "海南州", 101150500, "882"),
])
def test_confirmed_region_pairs(province, boss_name, zhi_name, boss_code, zhi_id):
    assert region_map.city_for_boss_code(boss_code) == boss_name
    assert region_map.city_for_zhilian_id(zhi_id) == zhi_name
    for label in (boss_name, zhi_name):
        assert region_map.canonical_city(label, province) == zhi_name
        assert region_map.boss_code_for_city(label, province) == boss_code
        assert region_map.zhilian_id_for_city(label, province) == zhi_id
        check_fields({"city": label}, boss_name, {})
    if province == "湖北":
        assert boss_filters.map_value("district", "神农架林区", boss_name) == "429021"
    if province == "青海":
        assert boss_filters.map_value("district", "共和县", zhi_name) == "632521"
        assert zhilian_filters.map_value("district", "共和县", boss_name) == "5159"


def test_ambiguous_and_wrong_regions_are_not_coerced():
    assert region_map.boss_code_for_city("深圳市", "广东省") == 101280600
    assert region_map.boss_code_for_city("深圳", "广西") is None
    assert region_map.zhilian_id_for_city("昌吉", "甘肃") is None
    for name in ("昌吉市", "阿克苏市", "伊犁市", "未知市"):
        assert region_map.canonical_city(name) is None
    for name in ("台北", "朝阳区"):
        assert region_map.boss_code_for_city(name) is None
    assert region_map.zhilian_id_for_city("台湾") is None
    assert region_map.canonical_city("海南") is None
    for name in ("海南州", "海南藏族自治州"):
        assert region_map.canonical_city(name, "海南省") is None
        assert region_map.province_for_city(name) == "青海"
    with pytest.raises(Halt):
        check_fields({"city": "乌鲁木齐"}, "昌吉", {})


def test_generator_rejects_conflicts():
    boss = {"甲": {"province": "一", "boss_code": 1}}
    with pytest.raises(ValueError):
        builder._merge(boss, {"甲": {"province": "二", "zhilian_id": "2"}})
    with pytest.raises(ValueError):
        builder._merge({**boss, "乙": boss["甲"]}, {})
    with pytest.raises(ValueError):
        builder._merge({"昌吉": {"province": "新疆", "boss_code": 1},
                        "昌吉回族自治州": {"province": "新疆", "boss_code": 2}}, {})


@pytest.mark.parametrize("module,county,beijing,changchun", [
    (boss_filters, "652301", "110105", "220104"),
    (zhilian_filters, "5218", "2006", "2142"),
])
def test_scoped_districts(module, county, beijing, changchun):
    for city in ("昌吉回族自治州", "昌吉"):
        assert module.map_value("district", "昌吉市", city) == county
        assert module.map_value("district", county, city) == county
        assert "朝阳区" not in module._district_options(city)
    assert not module._district_options("未知城市")
    assert module.map_value("district", "朝阳区", "北京市") == beijing
    assert module.map_value("district", "朝阳区", "长春") == changchun


def test_chongqing_counties_are_grouped_under_the_municipality():
    tables = boss_filters._load()["district"]["by_city"]
    assert "县" not in tables
    assert len(tables["重庆"]) == 37
    assert {code for code in tables["重庆"].values() if code.startswith("5002")} == {
        "500229", "500230", "500231", "500233", "500235", "500236",
        "500237", "500238", "500240", "500241", "500242", "500243",
    }


@pytest.mark.parametrize("mapper,field,total,covered", [
    (boss_filters, "boss_code", 2935, 2934),
    (zhilian_filters, "zhilian_id", 2988, 2988),
])
def test_national_district_tables(mapper, field, total, covered):
    tables = mapper._load()["district"]["by_city"]
    assert sum(map(len, tables.values())) == total
    linked = set()
    for city, info in CITIES.items():
        if not info[field]:
            continue
        table = mapper._district_options(city)
        if not table:
            continue
        linked.update(key for key, value in tables.items() if value is table)
        for label in region_map.city_labels(city):
            assert mapper._district_options(label) == table
            for district, code in table.items():
                assert mapper.map_value("district", district, label) == code
                assert mapper.map_value("district", code, label) == code
    assert sum(len(tables[key]) for key in linked) == covered


def test_legacy_dictionary_and_missing_file(tmp_path, monkeypatch):
    path = tmp_path / "region_map.json"
    monkeypatch.setattr(region_map, "_REGION_FILE", path)
    region_map._load.cache_clear()
    try:
        assert region_map.boss_code_for_city("广州市") == 101280100
        path.write_text(json.dumps({"cities": {"示例": {
            "province": "甲", "boss_code": 123, "zhilian_id": "456",
        }}}), encoding="utf-8")
        region_map._load.cache_clear()
        assert region_map.boss_code_for_city("示例市") == 123
        assert region_map.zhilian_id_for_city("示例", "甲省") == "456"
    finally:
        region_map._load.cache_clear()


def test_zhilian_browser_never_chooses_first_by_default():
    from types import SimpleNamespace

    wrong = SimpleNamespace(text="乌鲁木齐")
    right = SimpleNamespace(text="昌吉回族自治州")
    assert BrowserPool._match_city_item([wrong, right], "894") is right
    for options in ([wrong], [], [right, right]):
        with pytest.raises(RuntimeError):
            BrowserPool._match_city_item(options, "894")


@pytest.mark.asyncio
async def test_legacy_zhilian_province_resolution_remains_distinct():
    from services.zhaopin_client import CityResolver

    resolver = CityResolver()
    resolver._cache.update({"吉林": "province", "海南": "province"})
    assert await resolver.resolve("吉林") == "province"
    assert await resolver.resolve("海南") == "province"
    assert await resolver.resolve("吉林市") == CITIES["吉林市"]["zhilian_id"]
    assert await resolver.resolve("伊犁哈萨克自治州") == "901"
    assert await resolver.resolve("白杨市") == "659012"
    assert await resolver.resolve("东沙群岛") is None


def test_province_suffixes_and_municipalities():
    for label in ("香港", "澳门"):
        assert region_map.canonical_city(label + "特别行政区") == label
    for province, city in [("宁夏回族自治区", "银川"), ("广西壮族自治区", "南宁"),
                           ("内蒙古自治区", "呼和浩特"), ("西藏自治区", "拉萨"),
                           ("上海市", "上海市")]:
        assert region_map.boss_code_for_city(city, province)
    assert region_map.canonical_city("台北市") == "台北"
    for label in ("台湾市", "海南州市", "临高市", "乐东市", "神农架市"):
        assert not region_map.canonical_city(label)
    assert region_map.canonical_city("临高县") == "临高"


def test_offline_rebuild_is_idempotent(tmp_path, monkeypatch):
    import sys

    path = tmp_path / "region_map.json"
    path.write_text(json.dumps(SNAPSHOT), encoding="utf-8")
    monkeypatch.setattr(builder, "_OUT_FILE", path)
    monkeypatch.setattr(builder, "_fetch", lambda url: pytest.fail("unexpected download"))
    monkeypatch.setattr(sys, "argv", ["build_region_map.py", "--from-existing"])
    assert builder.main() == 0
    assert json.loads(path.read_text(encoding="utf-8")) == SNAPSHOT


def test_source_parsing_rejects_name_collisions():
    boss = {"zpData": {"cityList": [
        {"name": p, "subLevelModelList": [{"name": "同名", "code": i}]}
        for i, p in enumerate(["甲省", "乙省"], 1)
    ]}}
    with pytest.raises(ValueError, match="冲突"):
        builder._parse_boss(json.dumps(boss).encode())
    zhi = [
        {"intKey": 1, "parentIntKey": 489, "value": "甲省"},
        {"intKey": 2, "parentIntKey": 489, "value": "乙省"},
        {"intKey": 3, "parentIntKey": 1, "strKey": "3", "value": "同名"},
        {"intKey": 4, "parentIntKey": 2, "strKey": "4", "value": "同名"},
    ]
    with pytest.raises(ValueError, match="冲突"):
        builder._parse_zhilian(json.dumps(zhi).encode())


def test_exported_job_catalog_matches_both_platforms():
    catalog = builder.build_catalog(CITIES)
    assert catalog == json.loads((builder._OUT_DIR / "region_catalog.json").read_bytes())
    assert builder.build_catalog(dict(reversed(CITIES.items()))) == catalog
    rows = catalog["cities"]
    assert len(rows) == 379
    assert sum("boss_zhipin" in r["sources"] for r in rows) == 373
    assert sum("zhilian" in r["sources"] for r in rows) == 375
    for row in rows:
        assert set(row) == {"province", "city", "aliases", "sources"}
        assert set(row["aliases"]) == set(region_map.city_labels(row["city"])) - {row["city"]}
        for source, mapper in (("boss_zhipin", boss_filters), ("zhilian", zhilian_filters)):
            districts = catalog["districts"].get(row["province"] + "/" + row["city"], {})
            expected = mapper._district_options(row["city"]) if source in row["sources"] else {}
            assert {d for d, sources in districts.items() if source in sources} == set(expected)
    assert catalog["districts"]["重庆/重庆"]["城口县"] == ["boss_zhipin", "zhilian"]
    assert not any(r["city"] in ("城口县", "草湖市") for r in rows)
