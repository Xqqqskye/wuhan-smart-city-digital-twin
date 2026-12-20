"""Reproducible importer for LAMDA-NeSy/ChinaTravel-Sandbox (CC-BY-4.0) Wuhan subset.

Downloads (or reads a local copy of) `ChinaTravel_sandbox_zh.zip`, converts BD-09 coordinates
to GCJ-02 (Amap coordinate system), classifies each POI into Wuhan's 6 functional travel zones,
builds spatial corridor / nearby-dining relations, and writes `server/data/chinatravel_wuhan.json`.

Usage:
    python server/scripts/import_chinatravel.py
    python server/scripts/import_chinatravel.py --zip /path/to/ChinaTravel_sandbox_zh.zip
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.rag import ZONE_LABELS, infer_wuhan_zone  # noqa: E402

HF_ZIP_URL = "https://huggingface.co/datasets/LAMDA-NeSy/ChinaTravel-Sandbox/resolve/main/raw/ChinaTravel_sandbox_zh.zip"
SOURCE_URL = "https://huggingface.co/datasets/LAMDA-NeSy/ChinaTravel-Sandbox"
OUTPUT_FILE = ROOT / "server" / "data" / "chinatravel_wuhan.json"

INDOOR_ATTR_TYPES = {"博物馆/纪念馆", "美术馆/艺术馆"}
OUTDOOR_ATTR_TYPES = {"公园", "自然风光", "大学校园", "商业街区", "历史古迹", "文化旅游区"}
NON_MEAL_CUISINES = {"面包甜点", "咖啡厅", "饮品店", "茶馆", "甜品", "奶茶"}
RECOMMENDED_CUISINES = {"湖北菜", "鄂菜", "本帮江浙菜"}


def bd09_to_gcj02(bd_lon: float, bd_lat: float) -> tuple[float, float]:
    """Convert Baidu BD-09 coordinates to Amap GCJ-02 coordinates (~5m precision)."""
    x_pi = math.pi * 3000.0 / 180.0
    x = bd_lon - 0.0065
    y = bd_lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * x_pi)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * x_pi)
    return round(z * math.cos(theta), 6), round(z * math.sin(theta), 6)


def metres_between(a: tuple[float, float], b: tuple[float, float]) -> int:
    lon = (b[0] - a[0]) * math.cos(math.radians((a[1] + b[1]) / 2))
    return round(111_195 * math.sqrt(lon * lon + (b[1] - a[1]) ** 2))


def _safe_float(val: str | None) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        num = float(s)
        return None if math.isnan(num) or num < 0 else round(num, 2)
    except ValueError:
        return None


def _format_hours(open_t: str | None, end_t: str | None) -> str:
    o = (open_t or "").strip()
    e = (end_t or "").strip()
    if o and e:
        return f"{o}-{e}"
    return ""


def convert_zip_to_bundle(zip_path: Path) -> dict:
    zf = zipfile.ZipFile(zip_path)
    places: list[dict] = []
    relations: list[dict] = []

    # 1. Attractions (334 real Wuhan attractions)
    att_rows = list(csv.DictReader(io.StringIO(zf.read("database/attractions/wuhan/attractions.csv").decode("utf-8-sig"))))
    attractions_for_graph: list[dict] = []
    for row in att_rows:
        name = (row.get("name") or "").strip()
        bd_lon, bd_lat = _safe_float(row.get("lon")), _safe_float(row.get("lat"))
        if not name or bd_lon is None or bd_lat is None:
            continue
        lng, lat = bd09_to_gcj02(bd_lon, bd_lat)
        zone, is_suburb = infer_wuhan_zone("", lng, lat, name)
        sub_type = (row.get("type") or "").strip()
        price = _safe_float(row.get("price"))
        hours = _format_hours(row.get("opentime"), row.get("endtime"))
        min_h = _safe_float(row.get("recommendmintime"))
        max_h = _safe_float(row.get("recommendmaxtime"))
        duration_mins = None
        if min_h is not None and max_h is not None and max_h > 0:
            duration_mins = max(30, min(240, round(((min_h + max_h) / 2.0) * 60)))
        elif min_h is not None and min_h > 0:
            duration_mins = max(30, min(240, round(min_h * 60)))

        venue = "indoor" if sub_type in INDOOR_ATTR_TYPES else ("outdoor" if sub_type in OUTDOOR_ATTR_TYPES else "unknown")
        price_desc = "免费开放" if price == 0 else (f"参考门票 {price:g} 元/人" if price is not None else "门票待核实")
        dur_desc = f"，建议游玩约 {duration_mins} 分钟" if duration_mins else ""
        hours_desc = f"，参考开放 {hours}" if hours else ""
        pid = f"ct-wh-attr-{row.get('id', len(places))}"
        entry = {
            "id": pid,
            "city": "武汉市",
            "canonicalName": name,
            "aliases": [name],
            "category": "attraction",
            "subType": sub_type,
            "district": "",
            "zone": zone,
            "isSuburb": is_suburb,
            "lng": lng,
            "lat": lat,
            "venue": venue,
            "ticketPrice": price,
            "openHours": hours,
            "closedWeekdays": [],
            "recommendDurationMins": duration_mins,
            "reservationPolicy": "unknown",
            "sourceTier": "benchmark",
            "sourceUrl": SOURCE_URL,
            "verifiedAt": "2026-08-01",
            "summary": f"{name}（{ZONE_LABELS.get(zone, zone)} · {sub_type or '景点'}），{price_desc}{hours_desc}{dur_desc}。来源：ChinaTravel-Sandbox (CC-BY-4.0)。",
        }
        places.append(entry)
        attractions_for_graph.append(entry)

    # 2. Restaurants (457 real Wuhan restaurants with signature dishes)
    res_rows = list(csv.DictReader(io.StringIO(zf.read("database/restaurants/wuhan/restaurants_wuhan.csv").decode("utf-8-sig"))))
    restaurants_for_graph: list[dict] = []
    for row in res_rows:
        name = (row.get("name") or "").strip()
        bd_lon, bd_lat = _safe_float(row.get("lon")), _safe_float(row.get("lat"))
        if not name or bd_lon is None or bd_lat is None:
            continue
        lng, lat = bd09_to_gcj02(bd_lon, bd_lat)
        zone, is_suburb = infer_wuhan_zone("", lng, lat, name)
        cuisine = (row.get("cuisine") or "").strip()
        price = _safe_float(row.get("price"))
        hours = _format_hours(row.get("opentime"), row.get("endtime"))
        dishes = (row.get("recommendedfood") or "").strip()[:180]
        if cuisine in NON_MEAL_CUISINES:
            dining_tier = "non_meal"
        elif cuisine in RECOMMENDED_CUISINES:
            dining_tier = "recommended"
        else:
            dining_tier = "normal"

        price_desc = f"人均约 {price:g} 元" if price is not None and price > 0 else "人均消费待核实"
        dish_desc = f"，招牌菜：{dishes}" if dishes else ""
        hours_desc = f"，营业 {hours}" if hours else ""
        pid = f"ct-wh-food-{row.get('id', len(places))}"
        entry = {
            "id": pid,
            "city": "武汉市",
            "canonicalName": name,
            "aliases": [name],
            "category": "food",
            "subType": cuisine,
            "district": "",
            "zone": zone,
            "isSuburb": is_suburb,
            "lng": lng,
            "lat": lat,
            "venue": "indoor",
            "ticketPrice": price,
            "openHours": hours,
            "closedWeekdays": [],
            "recommendDurationMins": 60,
            "diningTier": dining_tier,
            "signatureItems": dishes,
            "sourceTier": "benchmark",
            "sourceUrl": SOURCE_URL,
            "verifiedAt": "2026-08-01",
            "summary": f"{name}（{ZONE_LABELS.get(zone, zone)} · {cuisine or '餐饮'}），{price_desc}{hours_desc}{dish_desc}。",
        }
        places.append(entry)
        if dining_tier != "non_meal":
            restaurants_for_graph.append(entry)

    # 3. Accommodations (368 real Wuhan hotels)
    hot_rows = list(csv.DictReader(io.StringIO(zf.read("database/accommodations/wuhan/accommodations.csv").decode("utf-8-sig"))))
    for row in hot_rows:
        name = (row.get("name") or "").strip()
        bd_lon, bd_lat = _safe_float(row.get("lon")), _safe_float(row.get("lat"))
        if not name or bd_lon is None or bd_lat is None:
            continue
        lng, lat = bd09_to_gcj02(bd_lon, bd_lat)
        zone, is_suburb = infer_wuhan_zone("", lng, lat, name)
        feature = (row.get("featurehoteltype") or "").strip()
        price = _safe_float(row.get("price"))
        numbed = (row.get("numbed") or "").strip()
        price_desc = f"参考房价约 {price:g} 元/晚" if price is not None and price > 0 else "房价待核实"
        feat_desc = f"，特色：{feature}" if feature else ""
        bed_desc = f"，{numbed} 床" if numbed else ""
        pid = f"ct-wh-hotel-{row.get('id', len(places))}"
        entry = {
            "id": pid,
            "city": "武汉市",
            "canonicalName": name,
            "aliases": [name],
            "category": "hotel",
            "subType": feature,
            "district": "",
            "zone": zone,
            "isSuburb": is_suburb,
            "lng": lng,
            "lat": lat,
            "venue": "indoor",
            "ticketPrice": price,
            "openHours": "00:00-23:59",
            "closedWeekdays": [],
            "recommendDurationMins": 25,
            "signatureItems": f"{feature}{' · ' + numbed + '床' if numbed else ''}".strip(" ·"),
            "sourceTier": "benchmark",
            "sourceUrl": SOURCE_URL,
            "verifiedAt": "2026-08-01",
            "summary": f"{name}（{ZONE_LABELS.get(zone, zone)}住宿），{price_desc}{feat_desc}{bed_desc}。",
        }
        places.append(entry)

    # 4. Build spatial NEARBY_DINING relations (top 2 nearby non-casual restaurants within 1.2 km per urban attraction)
    for attr in attractions_for_graph:
        if attr["isSuburb"]:
            continue
        a_pt = (attr["lng"], attr["lat"])
        nearby = []
        for rest in restaurants_for_graph:
            if rest["zone"] != attr["zone"]:
                continue
            dist = metres_between(a_pt, (rest["lng"], rest["lat"]))
            if dist <= 1200:
                score = dist - (200 if rest["diningTier"] == "recommended" else 0)
                nearby.append((score, dist, rest))
        nearby.sort(key=lambda item: item[0])
        for _, dist, rest in nearby[:2]:
            relations.append({
                "src": attr["id"],
                "dst": rest["id"],
                "type": "NEARBY_DINING",
                "weight": round(max(0.2, 1.0 - dist / 1500.0), 2),
                "note": f"距{attr['canonicalName']}约 {dist}m（{rest['subType'] or '餐饮'}）",
            })

    # 5. Summary chunk documenting dataset provenance & license
    chunks = [
        {
            "id": "ct-wh-dataset-provenance",
            "parentDocId": "doc-chinatravel-wuhan",
            "city": "武汉市",
            "domain": "policy",
            "zone": "",
            "season": "all",
            "title": "武汉真实旅游实体库来源说明（ChinaTravel-Sandbox）",
            "text": (
                f"本系统已接入南京大学 LAMDA 实验室开源的 ChinaTravel-Sandbox（CC-BY-4.0）武汉真实旅游数据库，"
                f"涵盖 {len(att_rows)} 家景点（含门票、开放时间与推荐游玩时长）、{len(res_rows)} 家餐厅（含菜系、人均与招牌菜）及 "
                f"{len(hot_rows)} 家酒店（含参考房价与房型特色），坐标已由 BD-09 转换为 GCJ-02，并叠加 2026 年官方核验规则。"
            ),
            "tags": ["ChinaTravel", "数据源", "武汉", "景点", "餐厅", "酒店", "CC-BY-4.0"],
            "sourceTier": "benchmark",
            "sourceUrl": SOURCE_URL,
            "verifiedAt": "2026-08-01",
        }
    ]

    return {
        "version": 2,
        "dataset": "LAMDA-NeSy/ChinaTravel-Sandbox",
        "license": "CC-BY-4.0",
        "sourceUrl": SOURCE_URL,
        "city": "武汉市",
        "stats": {
            "attractions": len(att_rows),
            "restaurants": len(res_rows),
            "accommodations": len(hot_rows),
            "relations": len(relations),
        },
        "places": places,
        "relations": relations,
        "chunks": chunks,
    }


def main():
    parser = argparse.ArgumentParser(description="Import ChinaTravel-Sandbox Wuhan real dataset.")
    parser.add_argument("--zip", type=Path, default=None, help="Path to local ChinaTravel_sandbox_zh.zip")
    parser.add_argument("--out", type=Path, default=OUTPUT_FILE, help="Output JSON path")
    args = parser.parse_args()

    zip_path = args.zip
    if zip_path is None:
        zip_path = ROOT / "server" / "data" / "ChinaTravel_sandbox_zh.zip"
        if not zip_path.exists():
            print(f"Downloading {HF_ZIP_URL} -> {zip_path} ...")
            zip_path.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(HF_ZIP_URL, zip_path)

    bundle = convert_zip_to_bundle(zip_path)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {args.out} -> {bundle['stats']} (total places={len(bundle['places'])})")


if __name__ == "__main__":
    main()
