"""Deeper Spatial Reasoning & Real Dynamic City Data Engine for Wuhan City Agent.

Provides:
1. Route Corridor Buffer Search (`route_corridor_search`):
   Computes exact point-to-polyline distance against real Amap road geometry to find
   attractions, restaurants, hotels, charging stations, or parking lots within N metres
   along an actual route, annotated with `distanceToRouteM` and `alongProgress`.
2. Real-Road Isochrone Reachability Analysis (`isochrone_reachable_search`):
   Computes true travel-time reachability (walking / bicycling / transit / driving)
   via concurrent Amap routing probes and outputs a visualizable `isochronePolygon`.
3. Live Dynamic City Pulse (`fetch_live_city_pulse`):
   Concurrently fuses live Amap TMC corridor traffic (5 Wuhan arteries), live Amap
   weather, live Open-Meteo AQI & hourly precipitation probability, and Wuhan bridge
   odd-even restriction rules — zero static mock fabrication.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from server.critic import audit_commute_constraints
from server.rag import LocalHybridRAG, get_rag_engine
from server.telemetry import trace_span

logger = logging.getLogger("travel.spatial")

# Well-known Wuhan transit hubs & anchors (GCJ-02) for instant zero-latency resolution
WUHAN_HUBS: dict[str, tuple[float, float, str]] = {
    "武汉站": (114.424371, 30.607368, "武汉火车站"),
    "武汉火车站": (114.424371, 30.607368, "武汉火车站"),
    "汉口站": (114.254642, 30.619426, "汉口火车站"),
    "汉口火车站": (114.254642, 30.619426, "汉口火车站"),
    "武昌站": (114.316200, 30.528400, "武昌火车站"),
    "武昌火车站": (114.316200, 30.528400, "武昌火车站"),
    "天河机场": (114.208100, 30.783800, "武汉天河国际机场"),
    "光谷广场": (114.398212, 30.505506, "光谷广场"),
    "江汉路": (114.290328, 30.580972, "江汉路步行街"),
    "江汉路步行街": (114.290328, 30.580972, "江汉路步行街"),
    "黄鹤楼": (114.302548, 30.544884, "黄鹤楼"),
    "武汉大学": (114.364602, 30.536334, "武汉大学"),
    "湖北省博物馆": (114.365520, 30.561250, "湖北省博物馆"),
    "楚河汉街": (114.342240, 30.556750, "楚河汉街"),
    "汉口江滩": (114.302960, 30.592980, "汉口江滩"),
    "武汉天地": (114.312790, 30.606120, "武汉天地"),
    "徐东": (114.354180, 30.587780, "徐东商圈"),
    "街道口": (114.353980, 30.526990, "街道口"),
}

# 5 iconic Wuhan corridors for live Amap TMC traffic probing (with real GCJ-02 reference waypoints for offline resilience)
LIVE_TRAFFIC_CORRIDORS: list[dict[str, Any]] = [
    {
        "id": "yangtze_bridge",
        "name": "武汉长江大桥（武昌↔汉阳/汉口）",
        "zone": "跨江通道",
        "origin": (114.3025, 30.5447),
        "destination": (114.2890, 30.5786),
        "freeFlowKmh": 42.0,
        "refPolyline": [[114.3025, 30.5447], [114.2948, 30.5480], [114.2872, 30.5515], [114.2775, 30.5565], [114.2792, 30.5665], [114.2890, 30.5786]],
    },
    {
        "id": "donghu_shuiguohu",
        "name": "水果湖隧道-东湖听涛通道",
        "zone": "武昌/东湖",
        "origin": (114.3370, 30.5535),
        "destination": (114.3820, 30.5610),
        "freeFlowKmh": 46.0,
        "refPolyline": [[114.3370, 30.5535], [114.3490, 30.5565], [114.3645, 30.5612], [114.3820, 30.5610]],
    },
    {
        "id": "optics_valley_ave",
        "name": "光谷广场-光谷软件园干道",
        "zone": "光谷片区",
        "origin": (114.3982, 30.5055),
        "destination": (114.4135, 30.4765),
        "freeFlowKmh": 40.0,
        "refPolyline": [[114.3982, 30.5055], [114.4035, 30.4960], [114.4085, 30.4865], [114.4135, 30.4765]],
    },
    {
        "id": "hankou_riverside",
        "name": "汉口江滩-沿江大道-江汉路",
        "zone": "汉口沿江",
        "origin": (114.3128, 30.6061),
        "destination": (114.2903, 30.5810),
        "freeFlowKmh": 36.0,
        "refPolyline": [[114.3128, 30.6061], [114.3062, 30.5965], [114.2985, 30.5880], [114.2903, 30.5810]],
    },
    {
        "id": "wuhan_station_xudong",
        "name": "武汉站-欢乐大道-徐东走廊",
        "zone": "洪山/青山",
        "origin": (114.4244, 30.6074),
        "destination": (114.3542, 30.5878),
        "freeFlowKmh": 52.0,
        "refPolyline": [[114.4244, 30.6074], [114.4055, 30.6015], [114.3830, 30.5945], [114.3542, 30.5878]],
    },
]

_LIVE_PULSE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _amap_key() -> str:
    return (os.getenv("AMAP_WEB_SERVICE_KEY") or os.getenv("VITE_AMAP_KEY") or "").strip()


def _haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lon1, lat1 = a
    lon2, lat2 = b
    rad = math.pi / 180.0
    dlon = (lon2 - lon1) * rad
    dlat = (lat2 - lat1) * rad
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin(dlon / 2) ** 2
    return 6_371_000.0 * 2.0 * math.asin(min(1.0, math.sqrt(h)))


def _project_xy(p: tuple[float, float], ref_lat: float) -> tuple[float, float]:
    kx = 111_195.0 * math.cos(math.radians(ref_lat))
    ky = 111_195.0
    return p[0] * kx, p[1] * ky


def point_to_polyline_metrics(
    point: tuple[float, float],
    polyline: list[tuple[float, float]],
) -> tuple[int, float]:
    """Return `(min_distance_m, along_progress_0_to_1)` from `point` to a GCJ-02 polyline."""
    if not polyline:
        return 999_999, 0.0
    if len(polyline) == 1:
        return round(_haversine_m(point, polyline[0])), 0.0

    ref_lat = point[1]
    px, py = _project_xy(point, ref_lat)

    seg_lengths: list[float] = []
    cum = 0.0
    best_dist = float("inf")
    best_along = 0.0

    pts_xy = [_project_xy(pt, ref_lat) for pt in polyline]
    for i in range(len(pts_xy) - 1):
        ax, ay = pts_xy[i]
        bx, by = pts_xy[i + 1]
        dx, dy = bx - ax, by - ay
        seg_len_sq = dx * dx + dy * dy
        seg_len = math.sqrt(seg_len_sq)
        seg_lengths.append(seg_len)
        if seg_len_sq <= 1e-9:
            t = 0.0
        else:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
        cx, cy = ax + t * dx, ay + t * dy
        dist = math.hypot(px - cx, py - cy)
        if dist < best_dist:
            best_dist = dist
            best_along = cum + t * seg_len
        cum += seg_len

    total = max(cum, 1.0)
    return round(best_dist), round(max(0.0, min(1.0, best_along / total)), 3)


def _sample_polyline(polyline: list[tuple[float, float]], max_points: int = 48) -> list[list[float]]:
    if len(polyline) <= max_points:
        return [[round(p[0], 6), round(p[1], 6)] for p in polyline]
    step = (len(polyline) - 1) / (max_points - 1)
    sampled = [polyline[round(i * step)] for i in range(max_points)]
    return [[round(p[0], 6), round(p[1], 6)] for p in sampled]


def _parse_amap_polyline(raw: str) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for pair in (raw or "").split(";"):
        parts = pair.split(",")
        if len(parts) != 2:
            continue
        try:
            pts.append((float(parts[0]), float(parts[1])))
        except ValueError:
            continue
    return pts


def _build_convex_hull(points: list[tuple[float, float]]) -> list[list[float]]:
    """Andrew's monotone chain convex hull (closed ring in GCJ-02) for isochrone visualization."""
    uniq = sorted(set((round(p[0], 6), round(p[1], 6)) for p in points))
    if len(uniq) < 3:
        return [[p[0], p[1]] for p in uniq]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in uniq:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(uniq):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    if hull:
        hull.append(hull[0])
    return [[p[0], p[1]] for p in hull]


async def resolve_wuhan_anchor(
    name: str,
    *,
    rag: LocalHybridRAG | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """Resolve a Wuhan place name into `{name, gcj: [lng, lat], source}`."""
    cleaned = (name or "").strip()
    if not cleaned:
        return None
    if cleaned in WUHAN_HUBS:
        lng, lat, label = WUHAN_HUBS[cleaned]
        return {"name": label, "gcj": [lng, lat], "source": "hub_index"}

    engine = rag or get_rag_engine()
    fact = engine.lookup_place_fact(cleaned, "武汉市")
    if fact and fact.get("lng") is not None and fact.get("lat") is not None:
        return {"name": fact["canonicalName"], "gcj": [fact["lng"], fact["lat"]], "source": "rag_fact"}

    for hub_key, (lng, lat, label) in WUHAN_HUBS.items():
        if hub_key in cleaned or cleaned in hub_key:
            return {"name": label, "gcj": [lng, lat], "source": "hub_partial"}

    key = _amap_key()
    if key and client is not None:
        try:
            resp = await client.get(
                "https://restapi.amap.com/v5/place/text",
                params={"key": key, "keywords": cleaned, "region": "武汉市", "city_limit": "true", "page_size": 1},
            )
            pois = resp.json().get("pois") or []
            if pois and pois[0].get("location"):
                parts = pois[0]["location"].split(",")
                return {
                    "name": pois[0].get("name") or cleaned,
                    "gcj": [float(parts[0]), float(parts[1])],
                    "source": "amap_poi",
                }
        except Exception as exc:
            logger.warning("amap geocode failed for %r: %r", cleaned, exc)
    return None


async def _fetch_amap_route(
    origin: tuple[float, float],
    destination: tuple[float, float],
    *,
    mode: str = "driving",
    client: httpx.AsyncClient | None = None,
    need_polyline: bool = False,
) -> dict[str, Any] | None:
    key = _amap_key()
    if not key or client is None:
        return None
    o_str = f"{origin[0]:.6f},{origin[1]:.6f}"
    d_str = f"{destination[0]:.6f},{destination[1]:.6f}"
    try:
        if mode == "transit":
            for extra_params in ({}, {"time": "10:00"}):
                resp = await client.get(
                    "https://restapi.amap.com/v5/direction/transit/integrated",
                    params={
                        "key": key,
                        "origin": o_str,
                        "destination": d_str,
                        "city1": "027",
                        "city2": "027",
                        "show_fields": "cost" + (",polyline" if need_polyline else ""),
                        **extra_params,
                    },
                )
                data = resp.json()
                transits = (data.get("route") or {}).get("transits") or []
                if data.get("status") == "1" and transits:
                    break
            else:
                return None
            t0 = transits[0]
            cost = t0.get("cost") or {}
            dur_s = float(cost.get("duration") or t0.get("duration") or 0)
            dist_m = float(t0.get("distance") or 0)
            fare = float(cost.get("transit_fee")) if cost.get("transit_fee") not in (None, "", []) else None
            poly: list[tuple[float, float]] = []
            if need_polyline:
                for seg in t0.get("segments") or []:
                    walk = seg.get("walking") or {}
                    for st in walk.get("steps") or []:
                        poly.extend(_parse_amap_polyline((st.get("polyline") or {}).get("polyline") or st.get("polyline") or ""))
                    bus = seg.get("bus") or {}
                    for line in bus.get("buslines") or []:
                        poly.extend(_parse_amap_polyline((line.get("polyline") or {}).get("polyline") or line.get("polyline") or ""))
            return {
                "distanceM": round(dist_m),
                "durationMins": max(1, round(dur_s / 60.0)),
                "fareYuan": round(fare, 1) if fare is not None else None,
                "polyline": poly,
                "source": "amap_live_transit",
            }
        endpoint = {
            "driving": "https://restapi.amap.com/v5/direction/driving",
            "walking": "https://restapi.amap.com/v5/direction/walking",
            "bicycling": "https://restapi.amap.com/v5/direction/bicycling",
        }.get(mode, "https://restapi.amap.com/v5/direction/driving")
        show_fields = "cost" + (",polyline" if need_polyline else "")
        resp = await client.get(
            endpoint,
            params={"key": key, "origin": o_str, "destination": d_str, "show_fields": show_fields},
        )
        data = resp.json()
        paths = (data.get("route") or {}).get("paths") or []
        if data.get("status") != "1" or not paths:
            return None
        p0 = paths[0]
        cost = p0.get("cost") or {}
        dur_s = float(cost.get("duration") or p0.get("duration") or 0)
        dist_m = float(p0.get("distance") or 0)
        toll = float(cost.get("tolls")) if cost.get("tolls") not in (None, "", []) else None
        poly = []
        if need_polyline:
            for st in p0.get("steps") or []:
                poly.extend(_parse_amap_polyline(st.get("polyline") or ""))
        return {
            "distanceM": round(dist_m),
            "durationMins": max(1, round(dur_s / 60.0)),
            "fareYuan": round(toll, 1) if toll is not None else None,
            "polyline": poly,
            "source": f"amap_live_{mode}",
        }
    except Exception as exc:
        logger.warning("amap live %s route probe failed: %r", mode, exc)
        return None


def _estimate_route_fallback(origin: tuple[float, float], destination: tuple[float, float], mode: str) -> dict[str, Any]:
    straight = _haversine_m(origin, destination)
    detour = {"walking": 1.25, "bicycling": 1.25, "transit": 1.32, "driving": 1.30}.get(mode, 1.30)
    speed_mpm = {"walking": 75.0, "bicycling": 220.0, "transit": 360.0, "driving": 520.0}.get(mode, 360.0)
    overhead = {"transit": 10.0, "driving": 3.0}.get(mode, 0.0)
    dist = round(straight * detour)
    mins = max(1, round(dist / speed_mpm + overhead))
    # Build 6 intermediate points along the segment
    poly = [
        (origin[0] + (destination[0] - origin[0]) * i / 5, origin[1] + (destination[1] - origin[1]) * i / 5)
        for i in range(6)
    ]
    return {"distanceM": dist, "durationMins": mins, "fareYuan": None, "polyline": poly, "source": "geodesic_fallback"}


async def _fetch_amap_corridor_facilities(
    polyline: list[tuple[float, float]],
    *,
    kind: str,  # "charging" | "parking"
    buffer_m: int,
    client: httpx.AsyncClient | None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    key = _amap_key()
    if not key or client is None or not polyline:
        return []
    amap_type = "011100" if kind == "charging" else "150900"
    sample_indices = sorted({len(polyline) // 4, len(polyline) // 2, (3 * len(polyline)) // 4})
    anchors = [polyline[i] for i in sample_indices if 0 <= i < len(polyline)]

    async def _query_point(pt: tuple[float, float]):
        try:
            resp = await client.get(
                "https://restapi.amap.com/v5/place/around",
                params={
                    "key": key,
                    "location": f"{pt[0]:.6f},{pt[1]:.6f}",
                    "types": amap_type,
                    "radius": min(3000, max(800, buffer_m)),
                    "page_size": 10,
                    "show_fields": "business",
                },
            )
            return resp.json().get("pois") or []
        except Exception as exc:
            logger.warning("amap corridor POI query failed: %r", exc)
            return []

    batches = await asyncio.gather(*(_query_point(pt) for pt in anchors))
    seen: set[str] = set()
    hits: list[dict[str, Any]] = []
    for pois in batches:
        for poi in pois:
            pid = poi.get("id") or poi.get("name")
            if not pid or pid in seen:
                continue
            loc = (poi.get("location") or "").split(",")
            if len(loc) != 2:
                continue
            try:
                lng, lat = float(loc[0]), float(loc[1])
            except ValueError:
                continue
            dist_to_route, progress = point_to_polyline_metrics((lng, lat), polyline)
            if dist_to_route > buffer_m:
                continue
            seen.add(pid)
            biz = poi.get("business") or {}
            hits.append({
                "id": pid,
                "name": poi.get("name") or "",
                "category": "other",
                "facilityKind": kind,
                "gcj": [round(lng, 6), round(lat, 6)],
                "distanceToRouteM": dist_to_route,
                "alongProgress": progress,
                "address": poi.get("address") or "",
                "openHours": biz.get("opentime_today") or biz.get("opentime_week") or "",
                "sourceTier": "amap_live",
                "summary": f"距路线 {dist_to_route}m · {poi.get('address') or '实时高德POI（实时空位/枪态需运营方MCP）'}",
            })
    hits.sort(key=lambda x: x["distanceToRouteM"])
    return hits[:limit]


async def route_corridor_search(
    origin_name: str,
    destination_name: str,
    *,
    mode: str = "driving",
    category: str | None = None,  # "attraction" | "food" | "hotel" | "charging" | "parking" | None
    buffer_m: int = 800,
    max_price: float | None = None,
    reservation_free_only: bool = False,
    limit: int = 8,
    rag: LocalHybridRAG | None = None,
    client: httpx.AsyncClient | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Find verified Wuhan places or live facilities within `buffer_m` of the actual route."""
    engine = rag or get_rag_engine()
    engine.ensure_loaded_sync()

    with trace_span(
        "spatial.route_corridor",
        {"origin": origin_name, "destination": destination_name, "mode": mode, "buffer_m": buffer_m},
        trace_id=trace_id,
    ) as attrs:
        own_client = client is None
        http = client or httpx.AsyncClient(timeout=12.0)
        try:
            origin, dest = await asyncio.gather(
                resolve_wuhan_anchor(origin_name, rag=engine, client=http),
                resolve_wuhan_anchor(destination_name, rag=engine, client=http),
            )
            if not origin or not dest:
                return {"ok": False, "error": f"未能解析起终点坐标：{origin_name} -> {destination_name}", "places": []}

            o_pt = (origin["gcj"][0], origin["gcj"][1])
            d_pt = (dest["gcj"][0], dest["gcj"][1])
            route_info = await _fetch_amap_route(o_pt, d_pt, mode=mode, client=http, need_polyline=True)
            if not route_info or not route_info.get("polyline"):
                route_info = _estimate_route_fallback(o_pt, d_pt, mode)

            polyline = route_info["polyline"]
            places: list[dict[str, Any]] = []

            if category in {"charging", "parking"}:
                places = await _fetch_amap_corridor_facilities(
                    polyline, kind=category, buffer_m=buffer_m, client=http, limit=limit
                )
            else:
                scored: list[tuple[float, dict[str, Any]]] = []
                for e in engine._places_by_city.get("武汉", []):
                    if e["lng"] is None or e["lat"] is None:
                        continue
                    if category and e["category"] != category:
                        continue
                    if e["category"] == "food" and e["diningTier"] == "non_meal":
                        continue
                    if reservation_free_only and e["reservationPolicy"] == "required_ahead":
                        continue
                    if max_price is not None and e["ticketPrice"] is not None and e["ticketPrice"] > max_price:
                        continue
                    dist_m, progress = point_to_polyline_metrics((e["lng"], e["lat"]), polyline)
                    if dist_m > buffer_m:
                        continue
                    bonus = (220 if e["sourceTier"] == "official" else 0) + (180 if e["diningTier"] == "recommended" else 0)
                    rank_score = dist_m - bonus + engine.negative_feedback_penalty(e["canonicalName"])
                    scored.append((
                        rank_score,
                        {
                            "id": e["id"],
                            "name": e["canonicalName"],
                            "category": e["category"],
                            "zone": e["zone"],
                            "zoneLabel": e["zoneLabel"],
                            "gcj": [e["lng"], e["lat"]],
                            "distanceToRouteM": dist_m,
                            "alongProgress": progress,
                            "price": e["ticketPrice"],
                            "reservationPolicy": e["reservationPolicy"],
                            "closedWeekdays": e["closedWeekdays"],
                            "signatureItems": e["signatureItems"],
                            "sourceTier": e["sourceTier"],
                            "summary": f"距路线 {dist_m}m（行程 {round(progress * 100)}% 处）· {e['zoneLabel']}"
                            + (f" · 参考 ¥{e['ticketPrice']:.0f}" if e["ticketPrice"] is not None else ""),
                        },
                    ))
                scored.sort(key=lambda item: item[0])
                places = [item[1] for item in scored[:limit]]

            attrs["route_source"] = route_info["source"]
            attrs["hits"] = len(places)
            return {
                "ok": True,
                "origin": origin,
                "destination": dest,
                "mode": mode,
                "category": category or "all",
                "bufferM": buffer_m,
                "routeDistanceM": route_info["distanceM"],
                "routeDurationMins": route_info["durationMins"],
                "routeSource": route_info["source"],
                "corridorCoords": _sample_polyline(polyline, max_points=48),
                "count": len(places),
                "places": places,
            }
        finally:
            if own_client:
                await http.aclose()


async def isochrone_reachable_search(
    anchor_name: str,
    *,
    max_minutes: int = 30,
    mode: str = "transit",
    category: str | None = None,
    max_price: float | None = None,
    reservation_free_only: bool = False,
    limit: int = 8,
    use_live_routing: bool = True,
    rag: LocalHybridRAG | None = None,
    client: httpx.AsyncClient | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Compute true road/transit N-minute reachability (isochrone) from `anchor_name`."""
    engine = rag or get_rag_engine()
    engine.ensure_loaded_sync()
    max_minutes = max(5, min(90, int(max_minutes)))

    with trace_span(
        "spatial.isochrone",
        {"anchor": anchor_name, "mode": mode, "max_minutes": max_minutes, "category": category or "all"},
        trace_id=trace_id,
    ) as attrs:
        own_client = client is None
        http = client or httpx.AsyncClient(timeout=12.0)
        try:
            anchor = await resolve_wuhan_anchor(anchor_name, rag=engine, client=http)
            if not anchor:
                return {"ok": False, "error": f"未能解析出发点坐标：{anchor_name}", "places": []}

            a_pt = (anchor["gcj"][0], anchor["gcj"][1])
            # Generous straight-line pre-filter bound before real road routing verification
            max_straight_m = {
                "walking": max_minutes * 95,
                "bicycling": max_minutes * 260,
                "transit": max_minutes * 520,
                "driving": max_minutes * 800,
            }.get(mode, max_minutes * 520)

            candidates: list[tuple[float, float, dict[str, Any]]] = []
            for e in engine._places_by_city.get("武汉", []):
                if e["lng"] is None or e["lat"] is None:
                    continue
                if category and e["category"] != category:
                    continue
                if e["category"] == "food" and e["diningTier"] == "non_meal":
                    continue
                if reservation_free_only and e["reservationPolicy"] == "required_ahead":
                    continue
                if max_price is not None and e["ticketPrice"] is not None and e["ticketPrice"] > max_price:
                    continue
                straight = _haversine_m(a_pt, (e["lng"], e["lat"]))
                if straight < 120 or straight > max_straight_m:
                    continue
                quality_bonus = (
                    (1200.0 if e["sourceTier"] == "official" else 0.0)
                    + (600.0 if e["diningTier"] == "recommended" else 0.0)
                )
                candidates.append((straight - quality_bonus, straight, e))

            candidates.sort(key=lambda item: (item[0], item[1]))
            probe_pool = [item[2] for item in candidates[:14]]

            sem = asyncio.Semaphore(5)

            async def _probe(entry: dict[str, Any]) -> dict[str, Any]:
                dst = (entry["lng"], entry["lat"])
                info = None
                if use_live_routing:
                    async with sem:
                        info = await _fetch_amap_route(a_pt, dst, mode=mode, client=http, need_polyline=False)
                if not info:
                    info = _estimate_route_fallback(a_pt, dst, mode)
                return {
                    "id": entry["id"],
                    "name": entry["canonicalName"],
                    "category": entry["category"],
                    "zone": entry["zone"],
                    "zoneLabel": entry["zoneLabel"],
                    "gcj": [entry["lng"], entry["lat"]],
                    "travelMinutes": info["durationMins"],
                    "distanceM": info["distanceM"],
                    "fareYuan": info["fareYuan"],
                    "routingSource": info["source"],
                    "price": entry["ticketPrice"],
                    "reservationPolicy": entry["reservationPolicy"],
                    "closedWeekdays": entry["closedWeekdays"],
                    "signatureItems": entry["signatureItems"],
                    "sourceTier": entry["sourceTier"],
                    "summary": f"{mode} 约 {info['durationMins']} 分钟（{info['distanceM']/1000:.1f}km）· {entry['zoneLabel']}"
                    + (f" · 参考 ¥{entry['ticketPrice']:.0f}" if entry["ticketPrice"] is not None else ""),
                }

            probed = await asyncio.gather(*(_probe(e) for e in probe_pool))
            reachable = [p for p in probed if p["travelMinutes"] <= max_minutes]
            reachable.sort(key=lambda p: (p["travelMinutes"], p["distanceM"]))
            selected = reachable[:limit]

            hull_pts = [a_pt] + [(p["gcj"][0], p["gcj"][1]) for p in reachable]
            polygon = _build_convex_hull(hull_pts) if len(hull_pts) >= 3 else []
            live_count = sum(1 for p in selected if str(p["routingSource"]).startswith("amap_live"))
            attrs["reachable_count"] = len(selected)
            attrs["live_routed"] = live_count
            return {
                "ok": True,
                "anchor": anchor,
                "mode": mode,
                "maxMinutes": max_minutes,
                "category": category or "all",
                "routingSource": "amap_live" if live_count > 0 else "geodesic_fallback",
                "probedCount": len(probe_pool),
                "count": len(selected),
                "places": selected,
                "isochronePolygon": polygon,
            }
        finally:
            if own_client:
                await http.aclose()


def _aqi_level_zh(us_aqi: float | None) -> tuple[str, str]:
    if us_aqi is None:
        return "未知", "暂缺实时空气质量数据"
    if us_aqi <= 50:
        return "优", "空气清新，非常适合户外活动与骑行"
    if us_aqi <= 100:
        return "良", "空气质量良好，适合正常出行"
    if us_aqi <= 150:
        return "轻度污染", "敏感人群建议减少长时间剧烈户外运动"
    if us_aqi <= 200:
        return "中度污染", "建议佩戴口罩并优先选择室内场馆或地铁出行"
    return "重度污染", "尽量避免户外长时间停留，建议室内行程与公共交通"


async def fetch_live_city_pulse(
    *,
    force_refresh: bool = False,
    client: httpx.AsyncClient | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Aggregate REAL live Wuhan dynamic city telemetry (Amap TMC + Amap Weather + Open-Meteo AQI/Rain + Bridge Rule)."""
    now = time.time()
    if not force_refresh and _LIVE_PULSE_CACHE["data"] and (now - _LIVE_PULSE_CACHE["ts"]) < 90:
        return {**_LIVE_PULSE_CACHE["data"], "cached": True}

    with trace_span("city_data.live_pulse", {"force_refresh": force_refresh}, trace_id=trace_id) as attrs:
        own_client = client is None
        http = client or httpx.AsyncClient(timeout=10.0)
        key = _amap_key()
        try:
            async def _probe_corridor(cor: dict[str, Any]) -> dict[str, Any]:
                fallback_row = {
                    "id": cor["id"],
                    "name": cor["name"],
                    "zone": cor["zone"],
                    "level": "离线参考",
                    "liveSpeedKmh": None,
                    "liveDurationMins": None,
                    "congestionIndex": None,
                    "polyline": cor.get("refPolyline") or [list(cor["origin"]), list(cor["destination"])],
                    "source": "corridor_reference_offline",
                }
                if not key:
                    return fallback_row
                for attempt in range(2):
                    try:
                        resp = await http.get(
                            "https://restapi.amap.com/v5/direction/driving",
                            params={
                                "key": key,
                                "origin": f"{cor['origin'][0]:.5f},{cor['origin'][1]:.5f}",
                                "destination": f"{cor['destination'][0]:.5f},{cor['destination'][1]:.5f}",
                                "show_fields": "cost,tmcs,polyline",
                            },
                        )
                        data = resp.json()
                        p0 = ((data.get("route") or {}).get("paths") or [None])[0]
                        if data.get("status") != "1" or not p0:
                            if attempt == 0:
                                await asyncio.sleep(0.25)
                                continue
                            return fallback_row
                        dist_m = float(p0.get("distance") or 0)
                        dur_s = float((p0.get("cost") or {}).get("duration") or 1)
                        speed_kmh = round((dist_m / 1000.0) / max(dur_s / 3600.0, 0.01), 1)
                        c_idx = round(max(1.0, min(3.2, cor["freeFlowKmh"] / max(speed_kmh, 8.0))), 2)
                        tmc_stats = {"畅通": 0, "缓行": 0, "拥堵": 0, "严重拥堵": 0}
                        corridor_pts: list[tuple[float, float]] = []
                        for step in p0.get("steps") or []:
                            corridor_pts.extend(_parse_amap_polyline(step.get("polyline") or ""))
                            for tmc in step.get("tmcs") or []:
                                st = tmc.get("tmc_status") or ""
                                if st in tmc_stats:
                                    tmc_stats[st] += int(float(tmc.get("tmc_distance") or 0))
                        level = "畅通" if c_idx <= 1.45 else ("缓行" if c_idx <= 1.85 else ("拥堵" if c_idx <= 2.25 else "严重拥堵"))
                        return {
                            "id": cor["id"],
                            "name": cor["name"],
                            "zone": cor["zone"],
                            "distanceM": round(dist_m),
                            "liveDurationMins": max(1, round(dur_s / 60.0)),
                            "liveSpeedKmh": speed_kmh,
                            "congestionIndex": c_idx,
                            "level": level,
                            "tmcBreakdownM": tmc_stats,
                            "polyline": _sample_polyline(corridor_pts, max_points=40) if corridor_pts else fallback_row["polyline"],
                            "source": "amap_live_tmcs",
                        }
                    except Exception as exc:
                        if attempt == 0:
                            await asyncio.sleep(0.25)
                            continue
                        logger.warning("live TMC probe failed, using offline fallback geometry: %r", exc)
                        return fallback_row
                return fallback_row

            async def _fetch_weather() -> dict[str, Any]:
                if not key:
                    return {"source": "unavailable"}
                try:
                    resp = await http.get(
                        "https://restapi.amap.com/v3/weather/weatherInfo",
                        params={"key": key, "city": "420100", "extensions": "base"},
                    )
                    live = (resp.json().get("lives") or [None])[0]
                    if not live:
                        return {"source": "amap_error"}
                    return {
                        "source": "amap_live_weather",
                        "weather": live.get("weather"),
                        "temperatureC": live.get("temperature_float") or live.get("temperature"),
                        "humidityPct": live.get("humidity_float") or live.get("humidity"),
                        "wind": f"{live.get('winddirection', '')}风 {live.get('windpower', '')}级",
                        "reportTime": live.get("reporttime"),
                    }
                except Exception as exc:
                    logger.warning("amap live weather failed: %r", exc)
                    return {"source": "amap_error"}

            async def _fetch_air_and_rain() -> tuple[dict[str, Any], dict[str, Any]]:
                aqi_res: dict[str, Any] = {"source": "open_meteo_error"}
                rain_res: dict[str, Any] = {"source": "open_meteo_error"}
                try:
                    r_aqi, r_rain = await asyncio.gather(
                        http.get(
                            "https://air-quality-api.open-meteo.com/v1/air-quality",
                            params={"latitude": 30.5928, "longitude": 114.3055, "current": "pm2_5,pm10,us_aqi,nitrogen_dioxide,ozone"},
                        ),
                        http.get(
                            "https://api.open-meteo.com/v1/forecast",
                            params={
                                "latitude": 30.5928,
                                "longitude": 114.3055,
                                "hourly": "precipitation_probability,precipitation",
                                "forecast_days": 1,
                                "timezone": "Asia/Shanghai",
                            },
                        ),
                    )
                    cur = r_aqi.json().get("current") or {}
                    us_aqi = cur.get("us_aqi")
                    lvl, tip = _aqi_level_zh(us_aqi)
                    aqi_res = {
                        "source": "open_meteo_live_aqi",
                        "observedAt": cur.get("time"),
                        "usAqi": us_aqi,
                        "level": lvl,
                        "advice": tip,
                        "pm2_5": cur.get("pm2_5"),
                        "pm10": cur.get("pm10"),
                        "no2": cur.get("nitrogen_dioxide"),
                        "o3": cur.get("ozone"),
                    }
                    hourly = r_rain.json().get("hourly") or {}
                    probs = hourly.get("precipitation_probability") or []
                    bj_hour = (datetime.now(timezone.utc) + timedelta(hours=8)).hour
                    next6 = [p for p in probs[bj_hour : bj_hour + 6] if p is not None]
                    rain_res = {
                        "source": "open_meteo_live_forecast",
                        "next6hMaxRainProbPct": max(next6) if next6 else 0,
                    }
                except Exception as exc:
                    logger.warning("open-meteo rain forecast failed: %r", exc)
                return aqi_res, rain_res

            corridor_results, weather, (air_quality, rain_forecast) = await asyncio.gather(
                asyncio.gather(*(_probe_corridor(c) for c in LIVE_TRAFFIC_CORRIDORS)),
                _fetch_weather(),
                _fetch_air_and_rain(),
            )
            live_corridors = [c for c in corridor_results if c.get("source") == "amap_live_tmcs"]
            avg_idx = round(sum(c["congestionIndex"] for c in live_corridors) / len(live_corridors), 2) if live_corridors else None
            avg_speed = round(sum(c["liveSpeedKmh"] for c in live_corridors) / len(live_corridors), 1) if live_corridors else None
            restriction = audit_commute_constraints("", [])

            result = {
                "city": "武汉市",
                "realtime": bool(live_corridors),
                "fetchedAt": (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S CST"),
                "traffic": {
                    "source": "amap_live_tmcs" if live_corridors else "unavailable",
                    "probedCorridors": len(live_corridors),
                    "cityAvgCongestionIndex": avg_idx,
                    "cityAvgSpeedKmh": avg_speed,
                    "corridors": corridor_results,
                },
                "weather": {**weather, **rain_forecast},
                "airQuality": air_quality,
                "restriction": {
                    "date": restriction["date"],
                    "weekday": restriction["weekday"],
                    "rule": restriction["restrictionRule"],
                },
                "cached": False,
            }
            if live_corridors:
                _LIVE_PULSE_CACHE["ts"] = now
                _LIVE_PULSE_CACHE["data"] = result
            attrs["live_corridors"] = len(live_corridors)
            attrs["has_aqi"] = air_quality.get("source") == "open_meteo_live_aqi"
            return result
        finally:
            if own_client:
                await http.aclose()
