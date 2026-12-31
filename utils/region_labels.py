"""生成目录和运行时共用的名称规则，无配置或网络依赖。"""


def index_cities(cities: dict) -> dict:
    """保留原名优先级，避免把「昌吉市」这样的下属区县当作自治州。"""
    index = {}
    for name, info in cities.items():
        labels = [name, *info.get("aliases", [])]
        if name.endswith("市"):
            labels.append(name[:-1])
        elif (
            info.get("province")
            and (info.get("boss_code") and info.get("zhilian_id") or info.get("seed"))
            and not any(n.endswith(("自治州", "地区", "盟", "区", "县", "旗", "岛", "市")) for n in labels)
        ):
            labels.append(name + "市")
        entry = {**info, "canonical": name, "labels": []}
        for label in dict.fromkeys(labels):
            if (label not in cities or label == name) and label not in index:
                index[label] = entry
                entry["labels"].append(label)
    return index


def district_table(city: str, platform: str, by_city: dict, info: dict | None) -> dict:
    """区县表键使用平台原名或其去尾形式，不跨城市查找。"""
    name = info.get(f"{platform}_name", info["canonical"]) if info else city.strip()
    if name in by_city:
        return by_city[name]
    for suffix in ("特别行政区", "自治州", "地区", "盟", "市"):
        if name.endswith(suffix) and (info or suffix != "市"):
            short = name.removesuffix(suffix)
            if short in by_city:
                return by_city[short]
    if info:
        for label in (info["canonical"], *info.get("aliases", [])):
            if label in by_city:
                return by_city[label]
    return {}
