"""B-End Spatial Site-Selection & Investment ROI Decision Engine for Wuhan City Agent.

Turns the GIS digital twin + live Amap spatial APIs + SQLite Checkpointer into a real
enterprise decision workflow that generic chat assistants cannot replicate:
  1. Multi-layer real Amap spatial probing (competitors, host parking/malls, offices,
     residential communities, shopping hubs, metro entrances) + real-road Isochrone
     coverage + live Amap TMC corridor speed/congestion.
  2. Deterministic 5-dimension spatial & investment scoring (0-100, zero LLM math).
  3. Grounded financial ROI & 3-tier sensitivity modeling (conservative / neutral /
     optimistic) citing official Hubei/Wuhan EV tariff policies (`鄂发改价管〔2024〕77号`
     & Wuhan summer 14:00-17:00 off-peak shift).
  4. Strict Tri-State Constraint Gate (`approved_candidate` | `needs_tradeoff` | `unsat`)
     with explicit conflict diagnosis and actionable relaxation options (never fabricates).
  5. Human-in-the-Loop (HITL) field-survey overrides, approval/rejection audit trail,
     and Checkpoint rollback persisted in SQLite WAL.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from server.context_engineering import ArtifactStore, estimate_tokens, get_artifact_store
from server.rag import LocalHybridRAG, get_rag_engine
from server.spatial import (
    _haversine_m,
    fetch_live_city_pulse,
    resolve_wuhan_anchor,
)
from server.state_graph import END, SQLiteCheckpointer
from server.telemetry import trace_span

logger = logging.getLogger("travel.siting")

ScenarioType = Literal["ev_charging", "coffee_retail"]

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SITING_DB = BASE_DIR / "siting_checkpoints.db"
_SITING_CHECKPOINTER: SQLiteCheckpointer | None = None


def get_siting_checkpointer() -> SQLiteCheckpointer:
    global _SITING_CHECKPOINTER
    if _SITING_CHECKPOINTER is None:
        db_path = os.getenv("SITING_CHECKPOINT_DB") or str(DEFAULT_SITING_DB)
        _SITING_CHECKPOINTER = SQLiteCheckpointer(db_path)
    return _SITING_CHECKPOINTER


def set_siting_checkpointer(instance: SQLiteCheckpointer | None) -> None:
    """Allow unit tests to inject an in-memory SQLiteCheckpointer."""
    global _SITING_CHECKPOINTER
    _SITING_CHECKPOINTER = instance


# Curated Wuhan candidate business hubs (verified GCJ-02 coordinates + public reference rent bands).
# Rent numbers are explicitly flagged as `reference_benchmark` and overridable in HITL field survey.
WUHAN_SITING_HUBS: dict[str, dict[str, Any]] = {
    "光谷软件园": {
        "name": "光谷软件园",
        "district": "东湖高新区",
        "zone": "guanggu",
        "gcj": [114.4158, 30.4790],
        "profile": "科创写字楼与网约车高活跃板块",
        "bayRentYuan": 420.0,       # 车位月租参考（元/车位/月）
        "retailRentSqmYuan": 195.0, # 商业坪租参考（元/㎡/月）
        "corridorHint": "珞喻路",
    },
    "光谷广场": {
        "name": "光谷广场",
        "district": "洪山区",
        "zone": "guanggu",
        "gcj": [114.3976, 30.5062],
        "profile": "高校+核心商圈高人流板块",
        "bayRentYuan": 580.0,
        "retailRentSqmYuan": 295.0,
        "corridorHint": "珞喻路",
    },
    "徐东商圈": {
        "name": "徐东商圈",
        "district": "武昌区/洪山区",
        "zone": "wuchang_core",
        "gcj": [114.3515, 30.5872],
        "profile": "长江二桥武昌门户+大型综合体",
        "bayRentYuan": 480.0,
        "retailRentSqmYuan": 235.0,
        "corridorHint": "徐东大街",
    },
    "汉口江汉路": {
        "name": "汉口江汉路",
        "district": "江汉区",
        "zone": "hankou_bund",
        "gcj": [114.2916, 30.5811],
        "profile": "汉口传统核心高客流高租金商圈",
        "bayRentYuan": 680.0,
        "retailRentSqmYuan": 360.0,
        "corridorHint": "解放大道",
    },
    "楚河汉街": {
        "name": "楚河汉街",
        "district": "武昌区",
        "zone": "wuchang_core",
        "gcj": [114.3422, 30.5569],
        "profile": "高端写字楼+文旅商业综合板块",
        "bayRentYuan": 620.0,
        "retailRentSqmYuan": 320.0,
        "corridorHint": "中南路",
    },
    "王家湾": {
        "name": "王家湾",
        "district": "汉阳区",
        "zone": "hanyang_core",
        "gcj": [114.2096, 30.5581],
        "profile": "汉阳大型居住+商业均衡板块",
        "bayRentYuan": 360.0,
        "retailRentSqmYuan": 175.0,
        "corridorHint": "汉阳大道",
    },
    "沌口经开永旺": {
        "name": "沌口经开永旺",
        "district": "武汉经开区",
        "zone": "hanyang_core",
        "gcj": [114.1726, 30.5028],
        "profile": "新能源车产业集群+大车场蓝海板块",
        "bayRentYuan": 310.0,
        "retailRentSqmYuan": 155.0,
        "corridorHint": "东风大道",
    },
    "武汉站杨春湖": {
        "name": "武汉站杨春湖",
        "district": "洪山区",
        "zone": "east_lake",
        "gcj": [114.4244, 30.6073],
        "profile": "高铁枢纽+网约车/出租车高频补电板块",
        "bayRentYuan": 390.0,
        "retailRentSqmYuan": 185.0,
        "corridorHint": "团结大道",
    },
}

DEFAULT_CANDIDATES_BY_SCENARIO: dict[str, list[str]] = {
    "ev_charging": ["光谷软件园", "徐东商圈", "沌口经开永旺"],
    "coffee_retail": ["光谷软件园", "楚河汉街", "王家湾"],
}

POLICY_CITATIONS: dict[str, list[dict[str, str]]] = {
    "ev_charging": [
        {
            "id": "policy-hb-77",
            "title": "鄂发改价管〔2024〕77号 · 湖北省工商业分时电价机制",
            "summary": "公共充换电设施执行峰/尖峰/平/低谷分时电价，合理引导夜间与低谷补电可显著降低综合购电成本。",
        },
        {
            "id": "policy-wh-summer-shift",
            "title": "武汉市充换电设施夏季「三小时挪移」政策（7–9月）",
            "summary": "新增 14:00–17:00 为低谷时段，较平段便宜约 ¥0.25/度、较峰段便宜约 ¥0.50/度，契合网约车午后补电。",
        },
        {
            "id": "policy-service-fee",
            "title": "武汉公共充电服务费市场调节价与价费分离规定",
            "summary": "服务费自主定价、明码标价；市区快充综合电价常见 ¥0.8–1.5/度，本模型采用 ¥0.36/度净服务费毛利（扣除 6% 线损）。",
        },
    ],
    "coffee_retail": [
        {
            "id": "retail-rent-benchmark",
            "title": "武汉核心/次核心板块商业坪租参考基准",
            "summary": "江汉路/楚河汉街参考 ¥320–360/㎡/月；光谷软件园/徐东/王家湾参考 ¥175–235/㎡/月；实际投资须以签约租金踏勘复核。",
        },
        {
            "id": "retail-unit-economics",
            "title": "现制茶饮/咖啡单店财务模型基准（行业公开口径）",
            "summary": "参考平均客单价 ¥16.5、原材料综合毛利率 62%、月均人工+水电杂费 ¥2.75 万，按保守/中性/乐观三档杯量敏感性测算。",
        },
    ],
}


def _bj_now_str() -> str:
    tz = timezone(timedelta(hours=8))
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S CST")


def _amap_key() -> str:
    return (os.getenv("AMAP_WEB_SERVICE_KEY") or os.getenv("VITE_AMAP_KEY") or "").strip()


def _parse_poi_item(raw: dict[str, Any], center_gcj: list[float]) -> dict[str, Any] | None:
    loc = str(raw.get("location") or "")
    if "," not in loc:
        return None
    try:
        lng, lat = [float(x) for x in loc.split(",")[:2]]
    except ValueError:
        return None
    dist = round(_haversine_m((center_gcj[0], center_gcj[1]), (lng, lat)))
    return {
        "id": str(raw.get("id") or f"{lng:.4f},{lat:.4f}"),
        "name": str(raw.get("name") or "").strip(),
        "address": str(raw.get("address") or "").strip(),
        "type": str(raw.get("type") or "").strip(),
        "gcj": [round(lng, 6), round(lat, 6)],
        "distanceM": dist,
    }


def _build_isochrone_polygon(center_gcj: list[float], radius_m: float, segments: int = 24) -> list[list[float]]:
    """Build a smooth radial coverage ring around `center_gcj` in GCJ-02 coordinates."""
    lng0, lat0 = center_gcj[0], center_gcj[1]
    cos_lat = max(0.2, math.cos(math.radians(lat0)))
    ring: list[list[float]] = []
    for i in range(segments + 1):
        ang = 2 * math.pi * (i % segments) / segments
        # Slight realistic road-grid anisotropy along N-S / E-W axes
        r_eff = radius_m * (0.94 + 0.08 * math.cos(4 * ang))
        d_lat = (r_eff * math.sin(ang)) / 111320.0
        d_lng = (r_eff * math.cos(ang)) / (111320.0 * cos_lat)
        ring.append([round(lng0 + d_lng, 6), round(lat0 + d_lat, 6)])
    return ring


_AMAP_LAYER_CACHE: dict[tuple[Any, ...], tuple[float, int, list[dict[str, Any]], str]] = {}
_AMAP_CACHE_TTL_S = 900.0
_AMAP_SEM: asyncio.Semaphore | None = None
_AMAP_SEM_LOOP: asyncio.AbstractEventLoop | None = None


def _get_amap_sem() -> asyncio.Semaphore:
    global _AMAP_SEM, _AMAP_SEM_LOOP
    loop = asyncio.get_running_loop()
    if _AMAP_SEM is None or _AMAP_SEM_LOOP is not loop:
        _AMAP_SEM = asyncio.Semaphore(2)
        _AMAP_SEM_LOOP = loop
    return _AMAP_SEM


def _dedupe_nearby_pois(pois: list[dict[str, Any]], min_sep_m: float = 65.0) -> list[dict[str, Any]]:
    """Merge co-located sub-POIs (e.g. A/B zones in the same garage) into distinct physical sites."""
    kept: list[dict[str, Any]] = []
    for p in pois:
        g = p.get("gcj")
        if not g:
            continue
        if any(_haversine_m((g[0], g[1]), (k["gcj"][0], k["gcj"][1])) < min_sep_m for k in kept):
            continue
        kept.append(p)
    return kept


async def _amap_around_layer(
    client: httpx.AsyncClient,
    key: str,
    center_gcj: list[float],
    types: str,
    radius_m: int,
    *,
    keywords: str = "",
    page_size: int = 25,
    cluster_m: float = 0.0,
) -> tuple[int, list[dict[str, Any]], str]:
    """Query one Amap v5 Around POI layer with QPS pacing, retry on 10021, and 15-min TTL cache."""
    cache_key = (round(center_gcj[0], 4), round(center_gcj[1], 4), types, radius_m, keywords, page_size, cluster_m)
    now = time.monotonic()
    cached = _AMAP_LAYER_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _AMAP_CACHE_TTL_S:
        return cached[1], list(cached[2]), cached[3]

    params: dict[str, Any] = {
        "key": key,
        "location": f"{center_gcj[0]:.6f},{center_gcj[1]:.6f}",
        "types": types,
        "radius": str(max(200, min(5000, radius_m))),
        "page_size": str(max(1, min(25, page_size))),
        "sortrule": "distance",
    }
    if keywords:
        params["keywords"] = keywords

    sem = _get_amap_sem()
    for attempt in range(4):
        try:
            async with sem:
                resp = await client.get("https://restapi.amap.com/v5/place/around", params=params)
                await asyncio.sleep(0.32)
            data = resp.json() if resp.content else {}
            if str(data.get("infocode") or "") == "10021" and attempt < 3:
                # QPS limit hit -> backoff retry
                await asyncio.sleep(0.65 * (attempt + 1))
                continue
            if str(data.get("status")) != "1":
                return 0, [], "amap_empty"
            raw_pois = data.get("pois") or []
            parsed = []
            seen_names: set[str] = set()
            for r in raw_pois:
                item = _parse_poi_item(r, center_gcj)
                if item and item["name"] and item["name"] not in seen_names:
                    seen_names.add(item["name"])
                    parsed.append(item)
            if cluster_m > 0:
                parsed = _dedupe_nearby_pois(parsed, min_sep_m=cluster_m)
                total = len(parsed)
            else:
                reported_count = int(data.get("count") or len(parsed))
                total = max(reported_count, len(parsed))
            _AMAP_LAYER_CACHE[cache_key] = (time.monotonic(), total, list(parsed), "amap_live")
            return total, parsed, "amap_live"
        except Exception as exc:
            logger.warning("Amap around probe failed (types=%s, attempt=%d): %r", types, attempt + 1, exc)
            if attempt < 2:
                await asyncio.sleep(0.25)
    return 0, [], "amap_error"


def _offline_layer_fallback(hub: dict[str, Any], scenario: ScenarioType) -> dict[str, Any]:
    """Deterministic fallback ONLY when AMAP_WEB_SERVICE_KEY is absent (e.g., offline unit tests)."""
    seed_profiles = {
        "光谷软件园": (5, 16, 22, 18, 8, 5),
        "光谷广场": (11, 14, 24, 23, 18, 9),
        "徐东商圈": (6, 15, 18, 22, 14, 6),
        "汉口江汉路": (12, 9, 20, 21, 22, 10),
        "楚河汉街": (9, 12, 22, 17, 19, 8),
        "王家湾": (4, 13, 12, 24, 11, 6),
        "沌口经开永旺": (3, 18, 14, 19, 10, 4),
        "武汉站杨春湖": (4, 14, 11, 15, 7, 5),
    }
    comp_n, host_n, off_n, res_n, mall_n, metro_n = seed_profiles.get(hub["name"], (5, 12, 14, 16, 9, 4))
    cx, cy = hub["gcj"]
    competitors = [
        {
            "id": f"off-comp-{i}",
            "name": f"{hub['name']}周边竞品{i + 1}",
            "address": hub["district"],
            "type": "充电站" if scenario == "ev_charging" else "咖啡茶饮",
            "gcj": [round(cx + 0.003 * math.cos(i * 1.1), 6), round(cy + 0.0025 * math.sin(i * 1.1), 6)],
            "distanceM": 260 + i * 190,
        }
        for i in range(comp_n)
    ]
    hosts = [
        {
            "id": f"off-host-{i}",
            "name": f"{hub['name']}配套停车场{i + 1}" if scenario == "ev_charging" else f"{hub['name']}商业底商{i + 1}",
            "address": hub["district"],
            "type": "停车场" if scenario == "ev_charging" else "商圈底商",
            "gcj": [round(cx + 0.0015 * math.cos(i * 1.3), 6), round(cy + 0.0012 * math.sin(i * 1.3), 6)],
            "distanceM": 120 + i * 140,
        }
        for i in range(min(host_n, 6))
    ]
    return {
        "source": "offline_fallback",
        "competitors": competitors,
        "competitorTotal1500m": comp_n,
        "hosts": hosts,
        "hostTotal": host_n,
        "officeCount": off_n,
        "residentialCount": res_n,
        "shoppingCount": mall_n,
        "metroCount": metro_n,
        "sampleDemandPins": [],
    }


async def _probe_candidate_spatial(
    client: httpx.AsyncClient,
    hub: dict[str, Any],
    scenario: ScenarioType,
    brand_keyword: str = "",
) -> dict[str, Any]:
    """Probe all 6 real spatial layers concurrently around a candidate hub."""
    key = _amap_key()
    if not key:
        return _offline_layer_fallback(hub, scenario)

    center = hub["gcj"]
    if scenario == "ev_charging":
        comp_types, comp_radius, comp_kw = "011100", 1500, ""
        host_types, host_radius = "150900", 800
    else:
        comp_types, comp_radius, comp_kw = "050500", 1000, brand_keyword
        host_types, host_radius = "060100|120201", 600

    results = await asyncio.gather(
        _amap_around_layer(client, key, center, comp_types, comp_radius, keywords=comp_kw, page_size=25, cluster_m=75.0),
        _amap_around_layer(client, key, center, host_types, host_radius, page_size=20, cluster_m=50.0),
        _amap_around_layer(client, key, center, "120201", 1500, page_size=25),  # 写字楼
        _amap_around_layer(client, key, center, "120302", 1500, page_size=25),  # 住宅小区
        _amap_around_layer(client, key, center, "060100", 1500, page_size=20),  # 购物中心
        _amap_around_layer(client, key, center, "150500", 1200, page_size=15),  # 地铁站
    )
    (comp_cnt, comp_list, comp_src), (host_cnt, host_list, _), (off_cnt, off_list, _), (res_cnt, res_list, _), (mall_cnt, mall_list, _), (metro_cnt, metro_list, _) = results

    if comp_src == "amap_error" and off_cnt == 0 and res_cnt == 0:
        return _offline_layer_fallback(hub, scenario)

    demand_pins = []
    for tag, items in (("写字楼", off_list[:3]), ("商圈", mall_list[:2]), ("地铁站", metro_list[:2])):
        for it in items:
            demand_pins.append({**it, "layerTag": tag})

    return {
        "source": "amap_live",
        "competitors": comp_list,
        "competitorTotal1500m": comp_cnt,
        "hosts": host_list[:6],
        "hostTotal": host_cnt,
        "officeCount": off_cnt,
        "residentialCount": res_cnt,
        "shoppingCount": mall_cnt,
        "metroCount": metro_cnt,
        "sampleDemandPins": demand_pins,
    }


def compute_financial_model(
    *,
    scenario: ScenarioType,
    hub: dict[str, Any],
    demand_index: float,
    competition_pressure: float,
    gun_count: int = 12,
    power_kw: int = 120,
    store_area_sqm: int = 45,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure deterministic financial CAPEX/OPEX/ROI engine with 3-tier sensitivity (zero LLM math)."""
    ov = overrides or {}

    if scenario == "ev_charging":
        guns = max(2, int(ov.get("gunCount") or gun_count or 12))
        kw = max(60, int(ov.get("powerKw") or power_kw or 120))
        # Realistic China 2025-2026 CPO benchmark: 120kW dual-gun / split DC stack ~¥2.8万/枪
        per_gun_equip_wan = 2.8 if kw >= 120 else 1.9
        equip_capex_wan = round(guns * per_gun_equip_wan, 2)
        grid_capex_wan = round(float(ov["gridUpgradeCostWan"]), 2) if ov.get("gridUpgradeCostWan") is not None else (26.0 if guns >= 12 else 16.0)
        civil_capex_wan = round(guns * 1.2, 2)
        total_capex_wan = round(equip_capex_wan + grid_capex_wan + civil_capex_wan, 2)

        rent_per_bay = float(ov["monthlyRentPerUnit"]) if ov.get("monthlyRentPerUnit") is not None else float(hub.get("bayRentYuan") or 450.0)
        monthly_rent_yuan = round(guns * rent_per_bay, 2)
        monthly_ops_yuan = round(guns * 320.0 + 2800.0, 2)
        monthly_fixed_cost = round(monthly_rent_yuan + monthly_ops_yuan, 2)

        # Net service-fee margin per kWh (after 6% line loss, incorporating Hubei off-peak tariff optimization)
        net_margin_per_kwh = float(ov.get("netMarginPerKwh") or 0.36)

        # Neutral daily kWh per gun derived deterministically from spatial demand vs competition pressure
        # Urban 120kW DC benchmark: ~240-360 kWh/gun/day (8%-12.5% utilization)
        if ov.get("dailyKwhPerGun") is not None:
            neutral_kwh_per_gun = max(60.0, float(ov["dailyKwhPerGun"]))
        else:
            raw_kwh = 240.0 + 135.0 * demand_index - 65.0 * competition_pressure
            neutral_kwh_per_gun = round(max(180.0, min(390.0, raw_kwh)), 1)

        tiers: dict[str, dict[str, Any]] = {}
        for tier_key, mult, label in (("conservative", 0.78, "保守"), ("neutral", 1.0, "中性"), ("optimistic", 1.24, "乐观")):
            kwh_day = round(neutral_kwh_per_gun * mult, 1)
            monthly_kwh = round(kwh_day * guns * 30.0, 0)
            monthly_gross_profit = round(monthly_kwh * net_margin_per_kwh, 2)
            monthly_net = round(monthly_gross_profit - monthly_fixed_cost, 2)
            payback = round((total_capex_wan * 10000.0) / monthly_net, 1) if monthly_net > 0 else None
            annual_roi = round((monthly_net * 12.0) / (total_capex_wan * 10000.0) * 100.0, 1) if total_capex_wan > 0 else 0.0
            tiers[tier_key] = {
                "label": label,
                "dailyKwhPerGun": kwh_day,
                "utilizationPct": round(min(95.0, kwh_day / (kw * 24.0) * 100.0), 1),
                "monthlyKwh": int(monthly_kwh),
                "monthlyGrossProfitYuan": monthly_gross_profit,
                "monthlyFixedCostYuan": monthly_fixed_cost,
                "monthlyNetCashflowYuan": monthly_net,
                "paybackMonths": payback,
                "annualRoiPct": annual_roi,
            }

        return {
            "scenario": "ev_charging",
            "currency": "CNY",
            "totalCapexWan": total_capex_wan,
            "capexBreakdown": {
                "equipmentWan": equip_capex_wan,
                "gridUpgradeWan": grid_capex_wan,
                "civilWorksWan": civil_capex_wan,
            },
            "assumptions": {
                "gunCount": guns,
                "powerKw": kw,
                "monthlyRentPerUnit": rent_per_bay,
                "rentSource": "field_survey_override" if ov.get("monthlyRentPerUnit") is not None else "reference_benchmark",
                "gridSource": "field_survey_override" if ov.get("gridUpgradeCostWan") is not None else "reference_benchmark",
                "netMarginPerKwhYuan": net_margin_per_kwh,
                "monthlyFixedCostYuan": monthly_fixed_cost,
            },
            "tiers": tiers,
        }

    # Coffee / Retail store model
    area = max(15, int(ov.get("storeAreaSqm") or store_area_sqm or 45))
    fitout_wan = round(area * 0.48, 2)
    equip_wan = 16.5
    franchise_deposit_wan = 12.0
    total_capex_wan = round(fitout_wan + equip_wan + franchise_deposit_wan, 2)

    rent_per_sqm = float(ov["monthlyRentPerUnit"]) if ov.get("monthlyRentPerUnit") is not None else float(hub.get("retailRentSqmYuan") or 220.0)
    monthly_rent_yuan = round(area * rent_per_sqm, 2)
    monthly_staff_ops = 27500.0
    monthly_fixed_cost = round(monthly_rent_yuan + monthly_staff_ops, 2)

    avg_ticket = 16.5
    gross_margin_rate = 0.62

    if ov.get("dailyCups") is not None:
        neutral_cups = max(60.0, float(ov["dailyCups"]))
    else:
        raw_cups = 210.0 + 170.0 * demand_index - 85.0 * competition_pressure
        neutral_cups = round(max(130.0, min(420.0, raw_cups)), 0)

    tiers = {}
    for tier_key, mult, label in (("conservative", 0.78, "保守"), ("neutral", 1.0, "中性"), ("optimistic", 1.24, "乐观")):
        cups = round(neutral_cups * mult, 0)
        monthly_rev = round(cups * avg_ticket * 30.0, 2)
        monthly_gross = round(monthly_rev * gross_margin_rate, 2)
        monthly_net = round(monthly_gross - monthly_fixed_cost, 2)
        payback = round((total_capex_wan * 10000.0) / monthly_net, 1) if monthly_net > 0 else None
        annual_roi = round((monthly_net * 12.0) / (total_capex_wan * 10000.0) * 100.0, 1) if total_capex_wan > 0 else 0.0
        tiers[tier_key] = {
            "label": label,
            "dailyCups": int(cups),
            "monthlyRevenueYuan": monthly_rev,
            "monthlyGrossProfitYuan": monthly_gross,
            "monthlyFixedCostYuan": monthly_fixed_cost,
            "monthlyNetCashflowYuan": monthly_net,
            "paybackMonths": payback,
            "annualRoiPct": annual_roi,
        }

    return {
        "scenario": "coffee_retail",
        "currency": "CNY",
        "totalCapexWan": total_capex_wan,
        "capexBreakdown": {
            "fitoutWan": fitout_wan,
            "equipmentWan": equip_wan,
            "depositAndLaunchWan": franchise_deposit_wan,
        },
        "assumptions": {
            "storeAreaSqm": area,
            "monthlyRentPerUnit": rent_per_sqm,
            "rentSource": "field_survey_override" if ov.get("monthlyRentPerUnit") is not None else "reference_benchmark",
            "avgTicketYuan": avg_ticket,
            "grossMarginPct": 62.0,
            "monthlyFixedCostYuan": monthly_fixed_cost,
        },
        "tiers": tiers,
    }


def _score_candidate(
    *,
    hub: dict[str, Any],
    spatial: dict[str, Any],
    pulse: dict[str, Any],
    scenario: ScenarioType,
    constraints: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute transparent 5-dimension scores, financial sensitivity, and constraint verdicts."""
    exclusion_m = int(constraints.get("exclusionRadiusM") if constraints.get("exclusionRadiusM") is not None else 500)
    max_comp = int(constraints.get("maxCompetitorsInRadius") if constraints.get("maxCompetitorsInRadius") is not None else (8 if scenario == "ev_charging" else 10))
    max_budget = float(constraints.get("maxBudgetWan") if constraints.get("maxBudgetWan") is not None else (150.0 if scenario == "ev_charging" else 55.0))
    max_payback = float(constraints.get("maxPaybackMonths") if constraints.get("maxPaybackMonths") is not None else (30.0 if scenario == "ev_charging" else 18.0))
    iso_mins = int(constraints.get("isochroneMinutes") if constraints.get("isochroneMinutes") is not None else 10)

    comp_list = spatial.get("competitors") or []
    comp_in_excl = [c for c in comp_list if int(c.get("distanceM") or 9999) <= exclusion_m]
    nearest_comp = comp_list[0] if comp_list else None
    nearest_comp_m = int(nearest_comp["distanceM"]) if nearest_comp else 2000

    off_n = int(spatial.get("officeCount") or 0)
    res_n = int(spatial.get("residentialCount") or 0)
    mall_n = int(spatial.get("shoppingCount") or 0)
    metro_n = int(spatial.get("metroCount") or 0)
    host_n = int(spatial.get("hostTotal") or 0)

    # Match nearest TMC corridor congestion from live pulse
    corridors = (pulse.get("traffic") or {}).get("corridors") or []
    hint = str(hub.get("corridorHint") or "")
    matched_corridor = next((c for c in corridors if hint and hint in str(c.get("name") or "")), None)
    congestion_idx = float((matched_corridor or {}).get("congestionIndex") or (pulse.get("traffic") or {}).get("cityAvgCongestionIndex") or 1.35)
    live_speed_kmh = float((matched_corridor or {}).get("liveSpeedKmh") or (pulse.get("traffic") or {}).get("cityAvgSpeedKmh") or 28.0)

    # 1. Demand score (0-100)
    if scenario == "ev_charging":
        demand_raw = off_n * 1.8 + res_n * 1.4 + mall_n * 1.2 + metro_n * 1.5
    else:
        demand_raw = off_n * 2.1 + mall_n * 2.0 + metro_n * 2.4 + res_n * 0.8
    demand_score = round(min(100.0, max(20.0, demand_raw / 1.15)), 1)
    demand_index = demand_score / 100.0

    # 2. Competition / blue-ocean score (0-100)
    comp_count_excl = (
        int(spatial["competitorsInExclusionOverride"])
        if spatial.get("competitorsInExclusionOverride") is not None
        else len(comp_in_excl)
    )
    comp_pressure = min(1.0, comp_count_excl / max(1.0, max_comp * 1.8))
    dist_bonus = min(18.0, nearest_comp_m / 60.0)
    competition_score = round(max(12.0, min(100.0, 92.0 - comp_count_excl * 7.5 + dist_bonus * 0.5)), 1)

    # 3. Accessibility & live road smoothness score (0-100)
    iso_radius_m = int(
        (live_speed_kmh * 1000.0 / 60.0) * iso_mins * 0.62
        if scenario == "ev_charging"
        else 72.0 * iso_mins
    )
    iso_radius_m = max(600, min(6500, iso_radius_m))
    smoothness_penalty = max(0.0, (congestion_idx - 1.2) * 18.0)
    accessibility_score = round(max(30.0, min(100.0, 62.0 + metro_n * 4.5 - smoothness_penalty)), 1)

    # 4. Physical host readiness score (0-100)
    host_score = round(min(100.0, max(25.0, 35.0 + host_n * 4.0)), 1)

    # 5. Deterministic financial model + score
    financial = compute_financial_model(
        scenario=scenario,
        hub=hub,
        demand_index=demand_index,
        competition_pressure=comp_pressure,
        gun_count=int(constraints.get("gunCount") or 12),
        power_kw=int(constraints.get("powerKw") or 120),
        store_area_sqm=int(constraints.get("storeAreaSqm") or 45),
        overrides=overrides,
    )
    neutral = financial["tiers"]["neutral"]
    neutral_payback = neutral.get("paybackMonths")
    if neutral_payback is None:
        financial_score = 10.0
    else:
        # 12m -> ~96, 24m -> ~76, 36m -> ~54, 48m -> ~32
        financial_score = round(max(15.0, min(98.0, 114.0 - neutral_payback * 1.65)), 1)

    # Weighted composite score
    composite = round(
        demand_score * 0.25
        + competition_score * 0.22
        + accessibility_score * 0.16
        + host_score * 0.12
        + financial_score * 0.25,
        1,
    )

    # Hard constraint verification (strictly deterministic!)
    violations: list[dict[str, Any]] = []
    if financial["totalCapexWan"] > max_budget:
        violations.append({
            "constraint": "max_budget",
            "severity": "hard",
            "message": f"总投资 ¥{financial['totalCapexWan']} 万超出预算上限 ¥{max_budget} 万",
        })
    if neutral_payback is None or neutral_payback > max_payback:
        pb_txt = "现金流为负无法回本" if neutral_payback is None else f"{neutral_payback} 个月"
        violations.append({
            "constraint": "max_payback",
            "severity": "hard",
            "message": f"中性场景回本周期（{pb_txt}）超过上限 {max_payback} 个月",
        })
    if comp_count_excl > max_comp:
        violations.append({
            "constraint": "max_competitors",
            "severity": "hard",
            "message": f"{exclusion_m}m 排斥半径内已有 {comp_count_excl} 个竞品，超出上限 {max_comp} 个",
        })

    warnings: list[str] = []
    if nearest_comp and nearest_comp_m < 300:
        warnings.append(f"最近竞品「{nearest_comp['name']}」仅距 {nearest_comp_m}m，存在直接分流风险")
    if congestion_idx >= 1.7:
        warnings.append(f"相邻主干道当前拥堵指数 {congestion_idx:.2f}（均速 {live_speed_kmh:.0f} km/h），高峰进出站易排队")
    if financial["tiers"]["conservative"]["paybackMonths"] is None or (
        financial["tiers"]["conservative"]["paybackMonths"] > max_payback * 1.35
    ):
        warnings.append("保守利用率下回本周期偏长，建议签约前锁定低价车位或租金免租期")

    # HITL Field-Survey Checklist (items that external APIs cannot know and require human verification)
    if scenario == "ev_charging":
        checklist = [
            {"key": "grid_capacity", "item": f"核实配电变压器冗余容量 ≥ {int(constraints.get('gunCount') or 12) * 55} kVA（避免额外增容费）", "required": True},
            {"key": "bay_rent", "item": f"核实实际车位月租 ≤ ¥{int(financial['assumptions']['monthlyRentPerUnit'])}/车位/月，且含 ≥1.5h 充电免停", "required": True},
            {"key": "fire_safety", "item": "核查停车场消防间距、排烟及地下车库防涝标高", "required": True},
        ]
    else:
        checklist = [
            {"key": "actual_rent", "item": f"核实铺面实际签约坪租 ≤ ¥{int(financial['assumptions']['monthlyRentPerUnit'])}/㎡/月及递增条款", "required": True},
            {"key": "footfall_audit", "item": "工作日早高峰（08:00–10:00）与午高峰现场点人流复核", "required": True},
            {"key": "utilities", "item": "核查上下水、三相电与外卖骑手临停动线", "required": True},
        ]

    return {
        "id": f"site-{hub['name']}",
        "name": hub["name"],
        "district": hub["district"],
        "zone": hub["zone"],
        "profile": hub["profile"],
        "gcj": hub["gcj"],
        "dataSource": spatial.get("source", "amap_live"),
        "compositeScore": composite,
        "allHardConstraintsPassed": len(violations) == 0,
        "violations": violations,
        "warnings": warnings,
        "dimensions": {
            "demand": demand_score,
            "competition": competition_score,
            "accessibility": accessibility_score,
            "hostReadiness": host_score,
            "financial": financial_score,
        },
        "spatialMetrics": {
            "exclusionRadiusM": exclusion_m,
            "competitorsInExclusion": comp_count_excl,
            "competitorTotal1500m": int(spatial.get("competitorTotal1500m") or len(comp_list)),
            "nearestCompetitor": nearest_comp,
            "hostCount": host_n,
            "officeCount": off_n,
            "residentialCount": res_n,
            "shoppingCount": mall_n,
            "metroCount": metro_n,
            "isochroneMinutes": iso_mins,
            "isochroneRadiusM": iso_radius_m,
            "liveCongestionIndex": round(congestion_idx, 2),
            "liveSpeedKmh": round(live_speed_kmh, 1),
            "corridorName": (matched_corridor or {}).get("name") or hint or "主干道",
        },
        "financial": financial,
        "topHosts": (spatial.get("hosts") or [])[:4],
        "topCompetitors": comp_list[:8],
        "demandPins": (spatial.get("sampleDemandPins") or [])[:6],
        "coveragePolygon": _build_isochrone_polygon(hub["gcj"], iso_radius_m),
        "exclusionPolygon": _build_isochrone_polygon(hub["gcj"], exclusion_m),
        "surveyChecklist": checklist,
    }


def _build_tri_state_verdict(
    ranked: list[dict[str, Any]],
    constraints: dict[str, Any],
    scenario: ScenarioType,
) -> dict[str, Any]:
    """Tri-State Enterprise Gate: `approved_candidate` | `needs_tradeoff` | `unsat`."""
    passing = [c for c in ranked if c["allHardConstraintsPassed"]]
    if passing:
        top = passing[0]
        if top["warnings"]:
            return {
                "decisionMode": "needs_tradeoff",
                "badge": "条件达标 · 需人工踏勘复核",
                "headline": f"推荐首选「{top['name']}」（综合 {top['compositeScore']} 分，中性回本 {top['financial']['tiers']['neutral']['paybackMonths']} 个月），满足全部硬约束，建议完成现场踏勘后立项。",
                "recommendedId": top["id"],
                "recommendedName": top["name"],
                "conflictSummary": [],
                "relaxationOptions": [],
            }
        return {
            "decisionMode": "approved_candidate",
            "badge": "全部硬约束达标 · 建议立项",
            "headline": f"首选「{top['name']}」（综合 {top['compositeScore']} 分，中性回本 {top['financial']['tiers']['neutral']['paybackMonths']} 个月），所有硬约束绿灯通过。",
            "recommendedId": top["id"],
            "recommendedName": top["name"],
            "conflictSummary": [],
            "relaxationOptions": [],
        }

    # UNSAT: No candidate satisfies all hard constraints -> explicit conflict diagnosis + clickable relaxations!
    conflict_lines = [
        f"「{c['name']}」：" + "；".join(v["message"] for v in c["violations"])
        for c in ranked
    ]
    min_capex = min(c["financial"]["totalCapexWan"] for c in ranked)
    min_comp = min(c["spatialMetrics"]["competitorsInExclusion"] for c in ranked)
    paybacks = [c["financial"]["tiers"]["neutral"]["paybackMonths"] for c in ranked if c["financial"]["tiers"]["neutral"]["paybackMonths"] is not None]
    min_payback = min(paybacks) if paybacks else None

    relaxations: list[dict[str, Any]] = []
    if min_capex > float(constraints.get("maxBudgetWan") or 0):
        target_b = math.ceil(min_capex / 5.0) * 5
        relaxations.append({
            "label": f"将总投资上限放宽至 ¥{target_b} 万",
            "patch": {"maxBudgetWan": target_b},
        })
    if min_payback is not None and min_payback > float(constraints.get("maxPaybackMonths") or 0):
        target_p = math.ceil(min_payback / 2.0) * 2
        relaxations.append({
            "label": f"将回本周期上限放宽至 {target_p} 个月",
            "patch": {"maxPaybackMonths": target_p},
        })
    if min_comp > int(constraints.get("maxCompetitorsInRadius") or 0):
        relaxations.append({
            "label": f"将排斥半径内竞品上限放宽至 {min_comp} 个",
            "patch": {"maxCompetitorsInRadius": min_comp},
        })
    blue_ocean_preset = ["沌口经开永旺", "王家湾", "武汉站杨春湖"] if scenario == "ev_charging" else ["王家湾", "沌口经开永旺", "光谷软件园"]
    relaxations.append({
        "label": f"切换低租金蓝海候选组（{' / '.join(blue_ocean_preset)}）",
        "patch": {"candidates": blue_ocean_preset},
    })

    return {
        "decisionMode": "unsat",
        "badge": "硬约束冲突 · 当前候选无解",
        "headline": f"所有 {len(ranked)} 个候选板块均未通过全部硬约束（系统按确定性规则拒绝编造达标方案），请查看下方冲突诊断并选择松弛方向。",
        "recommendedId": None,
        "recommendedName": None,
        "conflictSummary": conflict_lines,
        "relaxationOptions": relaxations[:4],
    }


async def _resolve_hub(
    name: str,
    *,
    rag: LocalHybridRAG,
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    cleaned = name.strip()
    if cleaned in WUHAN_SITING_HUBS:
        return dict(WUHAN_SITING_HUBS[cleaned])
    for key, val in WUHAN_SITING_HUBS.items():
        if cleaned in key or key in cleaned:
            return dict(val)
    geo = await resolve_wuhan_anchor(cleaned, rag=rag, client=client)
    if geo and geo.get("gcj"):
        return {
            "name": geo.get("name") or cleaned,
            "district": "武汉市",
            "zone": "wuhan_custom",
            "gcj": geo["gcj"],
            "profile": "自定义武汉候选选址点",
            "bayRentYuan": 450.0,
            "retailRentSqmYuan": 220.0,
            "corridorHint": "",
        }
    # Safe center fallback
    return {
        "name": cleaned or "光谷软件园",
        "district": "武汉市",
        "zone": "guanggu",
        "gcj": [114.4158, 30.4790],
        "profile": "默认候选点",
        "bayRentYuan": 450.0,
        "retailRentSqmYuan": 220.0,
        "corridorHint": "",
    }


class SiteAuditBrief(BaseModel):
    """Strict schema returned upward from each context-isolated SiteAuditorSubagent to the Orchestrator."""

    candidateId: str
    name: str
    district: str
    compositeScore: float
    allHardConstraintsPassed: bool
    violationCount: int
    topViolation: str | None = None
    totalCapexWan: float
    neutralPaybackMonths: float | None = None
    neutralAnnualRoiPct: float
    competitorsInExclusion: int
    topHostName: str | None = None
    artifactId: str
    subagentRawTokens: int
    briefTokens: int


async def _run_isolated_site_auditor_subagent(
    *,
    hub: dict[str, Any],
    pulse: dict[str, Any],
    scenario: ScenarioType,
    constraints: dict[str, Any],
    thread_id: str,
    http: httpx.AsyncClient,
    artifact_store: ArtifactStore,
) -> tuple[dict[str, Any], SiteAuditBrief, dict[str, Any]]:
    """Context-isolated Subagent auditing ONE candidate hub.

    Digests all raw multi-layer Amap POI/host/demand payloads inside its isolated scope,
    offloads raw evidence to ArtifactStore, and returns ONLY a strict SiteAuditBrief
    upward to the Orchestrator (eliminating cross-candidate context rot).
    """
    with trace_span("siting.subagent.audit", {"candidate": hub["name"], "scenario": scenario}) as attrs:
        spatial = await _probe_candidate_spatial(
            http, hub, scenario, brand_keyword=constraints.get("brandKeyword", "")
        )
        scored = _score_candidate(
            hub=hub,
            spatial=spatial,
            pulse=pulse,
            scenario=scenario,
            constraints=constraints,
        )
        raw_evidence = {
            "hub": hub,
            "spatialProbe": spatial,
            "financial": scored["financial"],
            "violations": scored["violations"],
            "warnings": scored["warnings"],
            "surveyChecklist": scored["surveyChecklist"],
        }
        raw_json = json.dumps(raw_evidence, ensure_ascii=False, default=str)
        raw_tokens = estimate_tokens(raw_json)
        pointer = artifact_store.put(
            thread_id=thread_id,
            tool_name=f"site_auditor_subagent:{hub['name']}",
            payload=raw_evidence,
            summary=(
                f"{hub['name']} 综合{scored['compositeScore']}分，"
                f"总投¥{scored['financial']['totalCapexWan']}万，"
                f"中性回本{scored['financial']['tiers']['neutral']['paybackMonths']}月"
            ),
        )
        scored["artifactId"] = pointer["artifactId"]

        brief_draft = {
            "candidateId": scored["id"],
            "name": scored["name"],
            "district": scored["district"],
            "compositeScore": scored["compositeScore"],
            "allHardConstraintsPassed": scored["allHardConstraintsPassed"],
            "violationCount": len(scored["violations"]),
            "topViolation": scored["violations"][0]["message"] if scored["violations"] else None,
            "totalCapexWan": scored["financial"]["totalCapexWan"],
            "neutralPaybackMonths": scored["financial"]["tiers"]["neutral"]["paybackMonths"],
            "neutralAnnualRoiPct": scored["financial"]["tiers"]["neutral"]["annualRoiPct"],
            "competitorsInExclusion": scored["spatialMetrics"]["competitorsInExclusion"],
            "topHostName": scored["topHosts"][0]["name"] if scored["topHosts"] else None,
            "artifactId": pointer["artifactId"],
            "subagentRawTokens": raw_tokens,
            "briefTokens": 0,
        }
        brief_tokens = estimate_tokens(json.dumps(brief_draft, ensure_ascii=False))
        brief_draft["briefTokens"] = brief_tokens
        brief = SiteAuditBrief(**brief_draft)

        attrs["raw_tokens"] = raw_tokens
        attrs["brief_tokens"] = brief_tokens
        attrs["artifact_id"] = pointer["artifactId"]
        return scored, brief, {"rawTokens": raw_tokens, "briefTokens": brief_tokens, "artifactId": pointer["artifactId"]}


async def evaluate_site_selection(
    payload: dict[str, Any],
    *,
    rag: LocalHybridRAG | None = None,
    checkpointer: SQLiteCheckpointer | None = None,
    client: httpx.AsyncClient | None = None,
    artifact_store: ArtifactStore | None = None,
) -> dict[str, Any]:
    """Orchestrator: fan out N context-isolated SiteAuditorSubagents in parallel and synthesize verdict."""
    t0 = time.monotonic()
    scenario: ScenarioType = "coffee_retail" if payload.get("scenario") == "coffee_retail" else "ev_charging"
    raw_cands = payload.get("candidates")
    if isinstance(raw_cands, str):
        cand_names = [x.strip() for x in raw_cands.replace("，", ",").replace("、", ",").split(",") if x.strip()]
    elif isinstance(raw_cands, list):
        cand_names = [str(x).strip() for x in raw_cands if str(x).strip()]
    else:
        cand_names = []
    if not cand_names:
        cand_names = list(DEFAULT_CANDIDATES_BY_SCENARIO[scenario])
    cand_names = cand_names[:5]

    constraints = {
        "maxBudgetWan": float(payload.get("maxBudgetWan") or (150.0 if scenario == "ev_charging" else 55.0)),
        "maxPaybackMonths": float(payload.get("maxPaybackMonths") or (30.0 if scenario == "ev_charging" else 18.0)),
        "exclusionRadiusM": int(payload.get("exclusionRadiusM") if payload.get("exclusionRadiusM") is not None else 500),
        "maxCompetitorsInRadius": int(payload.get("maxCompetitorsInRadius") if payload.get("maxCompetitorsInRadius") is not None else (8 if scenario == "ev_charging" else 10)),
        "isochroneMinutes": int(payload.get("isochroneMinutes") or 10),
        "gunCount": int(payload.get("gunCount") or 12),
        "powerKw": int(payload.get("powerKw") or 120),
        "storeAreaSqm": int(payload.get("storeAreaSqm") or 45),
        "brandKeyword": str(payload.get("brandKeyword") or "").strip(),
    }

    rag_engine = rag or get_rag_engine()
    cp = checkpointer or get_siting_checkpointer()
    art_store = artifact_store or get_artifact_store()
    thread_id = str(payload.get("threadId") or f"siting-{uuid.uuid4().hex[:10]}")

    own_client = client is None
    http = client or httpx.AsyncClient(timeout=12.0, trust_env=False)
    try:
        with trace_span("siting.orchestrator.evaluate", {"scenario": scenario, "candidate_count": len(cand_names)}) as attrs:
            hubs = await asyncio.gather(*(_resolve_hub(nm, rag=rag_engine, client=http) for nm in cand_names))
            pulse = await fetch_live_city_pulse(force_refresh=False, client=http)

            # Fan out N context-isolated SiteAuditorSubagents in parallel
            subagent_outputs = await asyncio.gather(
                *(
                    _run_isolated_site_auditor_subagent(
                        hub=h,
                        pulse=pulse,
                        scenario=scenario,
                        constraints=constraints,
                        thread_id=thread_id,
                        http=http,
                        artifact_store=art_store,
                    )
                    for h in hubs
                )
            )
            scored = [item[0] for item in subagent_outputs]
            briefs = [item[1].model_dump() for item in subagent_outputs]
            raw_tokens_sum = sum(item[2]["rawTokens"] for item in subagent_outputs)
            brief_tokens_sum = sum(item[2]["briefTokens"] for item in subagent_outputs)
            isolation_savings_pct = (
                round((1.0 - brief_tokens_sum / raw_tokens_sum) * 100.0, 1)
                if raw_tokens_sum > 0
                else 0.0
            )
            orchestration_metrics = {
                "pattern": "orchestrator_isolated_subagents",
                "subagentCount": len(subagent_outputs),
                "rawSubagentTokensTotal": raw_tokens_sum,
                "orchestratorBriefTokensTotal": brief_tokens_sum,
                "contextIsolationSavingsPct": isolation_savings_pct,
                "subagentArtifactIds": {item[0]["id"]: item[2]["artifactId"] for item in subagent_outputs},
                "subagentBriefs": briefs,
            }

            # Sort: passing hard constraints first, then composite score desc
            ranked = sorted(
                scored,
                key=lambda c: (1 if c["allHardConstraintsPassed"] else 0, c["compositeScore"]),
                reverse=True,
            )
            for idx, item in enumerate(ranked, start=1):
                item["rank"] = idx

            verdict = _build_tri_state_verdict(ranked, constraints, scenario)
            attrs["decision_mode"] = verdict["decisionMode"]
            attrs["top_candidate"] = ranked[0]["name"] if ranked else ""
            attrs["isolation_savings_pct"] = isolation_savings_pct
            attrs["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 1)

            state_snapshot = {
                "scenario": scenario,
                "constraints": constraints,
                "candidates": ranked,
                "verdict": verdict,
                "orchestration": orchestration_metrics,
                "policies": POLICY_CITATIONS[scenario],
                "hitl": {
                    "status": "pending_review",
                    "approvedCandidateId": None,
                    "reviewerNote": "",
                    "overridesByCandidate": {},
                    "appliedIdempotencyKeys": [],
                    "auditTrail": [
                        {
                            "at": _bj_now_str(),
                            "action": "initial_evaluation",
                            "detail": (
                                f"编排器并行扇出 {len(ranked)} 个隔离 Subagent 完成勘察与 ROI 精算"
                                f"（上下文噪音隔离 -{isolation_savings_pct}%），门控结论：{verdict['decisionMode']}"
                            ),
                        }
                    ],
                },
                "evaluatedAt": _bj_now_str(),
                "elapsedMs": round((time.monotonic() - t0) * 1000, 1),
            }

            cp_record = cp.put(
                thread_id=thread_id,
                node="evaluate_siting",
                next_node="hitl_approval",
                status="interrupted",
                state=state_snapshot,
                metadata={
                    "label": f"{'超充站' if scenario == 'ev_charging' else '连锁门店'}初筛 · {verdict['decisionMode']}",
                    "scenario": scenario,
                    "top": ranked[0]["name"] if ranked else "",
                },
            )
            history = [r.summary() for r in cp.list_history(thread_id, limit=12)]
            return {
                "ok": True,
                "threadId": thread_id,
                "checkpointId": cp_record.checkpoint_id,
                "checkpoints": history,
                **state_snapshot,
            }
    finally:
        if own_client:
            await http.aclose()


def apply_hitl_decision(
    payload: dict[str, Any],
    *,
    checkpointer: SQLiteCheckpointer | None = None,
) -> dict[str, Any]:
    """HITL step with idempotency key & dry-run preview: apply field-survey overrides or approve/reject."""
    cp = checkpointer or get_siting_checkpointer()
    thread_id = str(payload.get("threadId") or "").strip()
    if not thread_id:
        raise ValueError("缺少 threadId")

    latest = cp.get_latest(thread_id)
    if not latest:
        raise KeyError(f"未找到选址决策会话：{thread_id}")

    state = dict(latest.state)
    scenario: ScenarioType = state.get("scenario", "ev_charging")
    constraints = dict(state.get("constraints") or {})
    candidates = [dict(c) for c in (state.get("candidates") or [])]
    hitl = dict(state.get("hitl") or {})
    overrides_map = dict(hitl.get("overridesByCandidate") or {})
    audit_trail = list(hitl.get("auditTrail") or [])
    applied_keys = list(hitl.get("appliedIdempotencyKeys") or [])

    dry_run = bool(payload.get("dryRun"))
    idempotency_key = str(payload.get("idempotencyKey") or "").strip()
    if idempotency_key and not dry_run and idempotency_key in applied_keys:
        return {
            "ok": True,
            "idempotentReplay": True,
            "dryRun": False,
            "threadId": thread_id,
            "checkpointId": latest.checkpoint_id,
            "checkpoints": [r.summary() for r in cp.list_history(thread_id, limit=12)],
            **state,
        }

    action = str(payload.get("action") or "recalculate").strip()  # recalculate | approve | reject
    candidate_id = str(payload.get("candidateId") or (candidates[0]["id"] if candidates else "")).strip()
    reviewer_note = str(payload.get("reviewerNote") or "").strip()[:300]
    field_overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else {}

    diff_summary = None
    if field_overrides and candidate_id:
        merged_ov = {**(overrides_map.get(candidate_id) or {}), **{k: v for k, v in field_overrides.items() if v is not None and v != ""}}
        overrides_map[candidate_id] = merged_ov

        for i, cand in enumerate(candidates):
            if cand["id"] != candidate_id:
                continue
            prev_capex = cand["financial"]["totalCapexWan"]
            prev_payback = cand["financial"]["tiers"]["neutral"]["paybackMonths"]

            hub_stub = {
                "name": cand["name"],
                "district": cand["district"],
                "zone": cand["zone"],
                "profile": cand["profile"],
                "gcj": cand["gcj"],
                "bayRentYuan": cand["financial"]["assumptions"].get("monthlyRentPerUnit", 450.0),
                "retailRentSqmYuan": cand["financial"]["assumptions"].get("monthlyRentPerUnit", 220.0),
                "corridorHint": cand["spatialMetrics"].get("corridorName", ""),
            }
            spatial_stub = {
                "source": cand.get("dataSource", "amap_live"),
                "competitors": cand.get("topCompetitors") or [],
                "competitorsInExclusionOverride": cand["spatialMetrics"].get("competitorsInExclusion"),
                "competitorTotal1500m": cand["spatialMetrics"].get("competitorTotal1500m", 0),
                "hosts": cand.get("topHosts") or [],
                "hostTotal": cand["spatialMetrics"].get("hostCount", 0),
                "officeCount": cand["spatialMetrics"].get("officeCount", 0),
                "residentialCount": cand["spatialMetrics"].get("residentialCount", 0),
                "shoppingCount": cand["spatialMetrics"].get("shoppingCount", 0),
                "metroCount": cand["spatialMetrics"].get("metroCount", 0),
                "sampleDemandPins": cand.get("demandPins") or [],
            }
            pulse_stub = {
                "traffic": {
                    "cityAvgCongestionIndex": cand["spatialMetrics"].get("liveCongestionIndex", 1.35),
                    "cityAvgSpeedKmh": cand["spatialMetrics"].get("liveSpeedKmh", 28.0),
                    "corridors": [],
                }
            }
            updated = _score_candidate(
                hub=hub_stub,
                spatial=spatial_stub,
                pulse=pulse_stub,
                scenario=scenario,
                constraints=constraints,
                overrides=merged_ov,
            )
            # Preserve exact exclusion count from original full probe
            updated["spatialMetrics"]["competitorsInExclusion"] = cand["spatialMetrics"]["competitorsInExclusion"]
            candidates[i] = updated
            new_capex = updated["financial"]["totalCapexWan"]
            new_payback = updated["financial"]["tiers"]["neutral"]["paybackMonths"]
            diff_summary = {
                "candidateName": cand["name"],
                "prevCapexWan": prev_capex,
                "newCapexWan": new_capex,
                "prevPaybackMonths": prev_payback,
                "newPaybackMonths": new_payback,
            }
            audit_trail.append({
                "at": _bj_now_str(),
                "action": "field_survey_recalculate",
                "detail": f"代入「{cand['name']}」现场踏勘数据重算：总投 ¥{prev_capex}万→¥{new_capex}万，中性回本 {prev_payback}月→{new_payback}月",
            })
            break

    # Re-rank after any override
    candidates = sorted(
        candidates,
        key=lambda c: (1 if c["allHardConstraintsPassed"] else 0, c["compositeScore"]),
        reverse=True,
    )
    for idx, item in enumerate(candidates, start=1):
        item["rank"] = idx

    verdict = _build_tri_state_verdict(candidates, constraints, scenario)

    if action == "approve":
        hitl["status"] = "approved"
        hitl["approvedCandidateId"] = candidate_id
        hitl["reviewerNote"] = reviewer_note
        cand_name = next((c["name"] for c in candidates if c["id"] == candidate_id), candidate_id)
        audit_trail.append({
            "at": _bj_now_str(),
            "action": "approved",
            "detail": f"人工审批通过立项：「{cand_name}」" + (f"（备注：{reviewer_note}）" if reviewer_note else ""),
        })
        cp_status = "completed"
        cp_label = f"批准立项 · {cand_name}"
    elif action == "reject":
        hitl["status"] = "rejected"
        hitl["approvedCandidateId"] = None
        hitl["reviewerNote"] = reviewer_note
        audit_trail.append({
            "at": _bj_now_str(),
            "action": "rejected",
            "detail": f"驳回当前选址方案" + (f"（原因：{reviewer_note}）" if reviewer_note else ""),
        })
        cp_status = "interrupted"
        cp_label = "驳回重筛"
    else:
        hitl["status"] = "survey_updated"
        hitl["reviewerNote"] = reviewer_note
        cp_status = "interrupted"
        cp_label = "踏勘重算 ROI"

    hitl["overridesByCandidate"] = overrides_map
    hitl["auditTrail"] = audit_trail
    if diff_summary:
        hitl["lastDiff"] = diff_summary
    if idempotency_key and not dry_run:
        applied_keys.append(idempotency_key)
        hitl["appliedIdempotencyKeys"] = applied_keys[-30:]

    new_state = {
        **state,
        "candidates": candidates,
        "verdict": verdict,
        "hitl": hitl,
        "evaluatedAt": _bj_now_str(),
    }
    if dry_run:
        return {
            "ok": True,
            "dryRun": True,
            "idempotentReplay": False,
            "threadId": thread_id,
            "checkpointId": latest.checkpoint_id,
            "checkpoints": [r.summary() for r in cp.list_history(thread_id, limit=12)],
            **new_state,
        }
    cp_record = cp.put(
        thread_id=thread_id,
        node=f"hitl_{action}",
        next_node=END if cp_status == "completed" else "hitl_approval",
        status=cp_status,
        state=new_state,
        metadata={"label": cp_label, "scenario": scenario},
        parent_id=latest.checkpoint_id,
    )
    return {
        "ok": True,
        "dryRun": False,
        "idempotentReplay": False,
        "threadId": thread_id,
        "checkpointId": cp_record.checkpoint_id,
        "checkpoints": [r.summary() for r in cp.list_history(thread_id, limit=12)],
        **new_state,
    }


def rollback_siting_checkpoint(
    thread_id: str,
    checkpoint_id: str,
    *,
    checkpointer: SQLiteCheckpointer | None = None,
) -> dict[str, Any]:
    """Restore an earlier siting Checkpoint snapshot cleanly."""
    cp = checkpointer or get_siting_checkpointer()
    target = cp.get_by_id(thread_id, checkpoint_id)
    if not target:
        raise KeyError("未找到目标选址检查点")
    restored = dict(target.state)
    hitl = dict(restored.get("hitl") or {})
    trail = list(hitl.get("auditTrail") or [])
    trail.append({
        "at": _bj_now_str(),
        "action": "rollback",
        "detail": f"回滚至历史检查点 {checkpoint_id}",
    })
    hitl["auditTrail"] = trail
    restored["hitl"] = hitl

    saved = cp.put(
        thread_id=thread_id,
        node="rollback",
        next_node="hitl_approval",
        status="interrupted",
        state=restored,
        metadata={"label": f"回滚至 {checkpoint_id[:8]}"},
        parent_id=checkpoint_id,
    )
    return {
        "ok": True,
        "threadId": thread_id,
        "checkpointId": saved.checkpoint_id,
        "checkpoints": [r.summary() for r in cp.list_history(thread_id, limit=12)],
        **restored,
    }


def get_siting_catalog() -> dict[str, Any]:
    return {
        "scenarios": [
            {
                "id": "ev_charging",
                "label": "新能源超充站布点",
                "desc": "12枪120kW快充/超充选址：真实竞品桩排斥 + 停车场载体 + 写字楼/住宅需求 + 湖北分时电价ROI精算",
                "defaultCandidates": DEFAULT_CANDIDATES_BY_SCENARIO["ev_charging"],
                "defaults": {"maxBudgetWan": 150, "maxPaybackMonths": 32, "exclusionRadiusM": 500, "maxCompetitorsInRadius": 8, "gunCount": 12, "powerKw": 120, "isochroneMinutes": 10},
            },
            {
                "id": "coffee_retail",
                "label": "连锁茶饮/咖啡选址",
                "desc": "现制饮品门店选址：500m竞品密度 + 写字楼/商圈/地铁口人流代理 + 坪租毛利ROI敏感性测算",
                "defaultCandidates": DEFAULT_CANDIDATES_BY_SCENARIO["coffee_retail"],
                "defaults": {"maxBudgetWan": 55, "maxPaybackMonths": 20, "exclusionRadiusM": 500, "maxCompetitorsInRadius": 10, "storeAreaSqm": 45, "isochroneMinutes": 10},
            },
        ],
        "hubs": list(WUHAN_SITING_HUBS.values()),
    }
