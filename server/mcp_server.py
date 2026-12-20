"""Standard Streamable HTTP MCP Server (Protocol 2025-06-18) for Wuhan City Agent.

Implements all three MCP primitives from *AI Agents in Action (2nd Ed.)* Ch 3 & Ch 10.2.8:
- Tools:     wuhan_rag_search, wuhan_nearby_places, agent_memory_get, agent_memory_save,
             government_service_search, realtime_traffic, wuhan_traffic_restriction
- Resources: wuhan://rag/status, wuhan://zones/{zone}/places, wuhan://users/{user_id}/memory
- Prompts:   wuhan_itinerary_brief

Run:
    uvicorn server.mcp_server:app --host 127.0.0.1 --port 8003
"""

from __future__ import annotations

import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from server.rag import ZONE_LABELS, get_rag_engine
from server.spatial import fetch_live_city_pulse, isochrone_reachable_search, route_corridor_search
from server.telemetry import trace_span

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env.local")

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "wuhan-city-mcp-server", "version": "1.0.0"}

_http_client: httpx.AsyncClient | None = None
_sessions: set[str] = set()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _http_client
    _http_client = httpx.AsyncClient(timeout=20, trust_env=False)
    get_rag_engine().ensure_loaded_sync()
    try:
        yield
    finally:
        await _http_client.aclose()
        _http_client = None


app = FastAPI(title="武汉城市智能体 MCP Server", lifespan=lifespan)

TOOLS_CATALOG = [
    {
        "name": "wuhan_rag_search",
        "description": "在武汉 5 表时空混合 RAG 知识库（含 ChinaTravel 1,184 真实实体与 2026 官方核验规则）中执行 BM25 + 向量混合检索。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "查询语句，例如：武昌正宗湖北菜、周一闭馆的博物馆"},
                "domain": {"type": "string", "enum": ["attraction", "dining", "hotel", "itinerary", "policy", "transit", "seasonal"]},
                "zone": {"type": "string", "enum": list(ZONE_LABELS.keys())},
                "topK": {"type": "integer", "minimum": 1, "maximum": 15, "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "wuhan_nearby_places",
        "description": "按 GCJ-02 经纬度、半径和预算价格带检索武汉周边真实景点、餐厅（含招牌菜）或酒店。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lng": {"type": "number"},
                "lat": {"type": "number"},
                "category": {"type": "string", "enum": ["attraction", "food", "hotel"], "default": "food"},
                "radiusM": {"type": "integer", "default": 2000},
                "minPrice": {"type": "number"},
                "maxPrice": {"type": "number"},
                "targetPrice": {"type": "number"},
                "limit": {"type": "integer", "default": 6},
            },
            "required": ["lng", "lat"],
        },
    },
    {
        "name": "agent_memory_get",
        "description": "MCP 记忆服务器：按语义检索用户的跨会话出行偏好与避坑记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "syncId": {"type": "string", "default": "default"},
                "userId": {"type": "string", "default": "default"},
                "topK": {"type": "integer", "default": 6},
            },
        },
    },
    {
        "name": "agent_memory_save",
        "description": "MCP 记忆服务器：保存用户出行偏好、避坑项或历史记忆到 SQLite 向量记忆表。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "kind": {"type": "string", "enum": ["preference", "avoid", "trip_note"], "default": "preference"},
                "syncId": {"type": "string", "default": "default"},
                "userId": {"type": "string", "default": "default"},
                "memory": {"type": "object"},
            },
        },
    },
    {
        "name": "government_service_search",
        "description": "检索武汉官方核验的景区开放/预约政策、限行通告与政务出行服务信息。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "topK": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "realtime_traffic",
        "description": "获取武汉五大核心通道的真实高德实时路况（TMC 拥堵状态、实测车速与拥堵指数），离线时自动回退至行政区样例。",
        "inputSchema": {
            "type": "object",
            "properties": {"district": {"type": "string", "default": ""}},
        },
    },
    {
        "name": "wuhan_traffic_restriction",
        "description": "计算指定日期武汉长江大桥、江汉桥（07:00–22:00）单双号限行规则。",
        "inputSchema": {
            "type": "object",
            "properties": {"date": {"type": "string", "description": "YYYY-MM-DD，留空为今日"}},
        },
    },
    {
        "name": "wuhan_route_corridor_search",
        "description": "沿真实高德路线缓冲区检索：找出从起点到终点沿线指定米数（bufferM）内的景点、口碑餐厅、酒店、充电站或停车场，返回距路线距离与行程进度。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "起点，如黄鹤楼"},
                "destination": {"type": "string", "description": "终点，如武汉站"},
                "mode": {"type": "string", "enum": ["driving", "transit", "walking", "bicycling"], "default": "driving"},
                "category": {"type": "string", "enum": ["attraction", "food", "hotel", "charging", "parking"]},
                "bufferM": {"type": "integer", "default": 800},
                "maxPrice": {"type": "number"},
                "reservationFreeOnly": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 6},
            },
            "required": ["origin", "destination"],
        },
    },
    {
        "name": "wuhan_isochrone_reachable",
        "description": "基于真实路网的 N 分钟等时圈可达性分析：找出从指定锚点出发在 maxMinutes 内步行/骑行/公交地铁/驾车可达的景点或餐厅，并返回可达多边形。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "anchor": {"type": "string", "description": "出发锚点，如光谷广场、黄鹤楼"},
                "maxMinutes": {"type": "integer", "default": 30},
                "mode": {"type": "string", "enum": ["transit", "driving", "walking", "bicycling"], "default": "transit"},
                "category": {"type": "string", "enum": ["attraction", "food", "hotel"]},
                "maxPrice": {"type": "number"},
                "reservationFreeOnly": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 6},
            },
            "required": ["anchor"],
        },
    },
    {
        "name": "wuhan_live_city_pulse",
        "description": "融合高德 5 条主干道实时 TMC 路况、高德实时天气、Open-Meteo 实时空气质量与未来 6 小时降水概率、以及长江大桥限行的武汉实时动态城市脉搏。",
        "inputSchema": {
            "type": "object",
            "properties": {"forceRefresh": {"type": "boolean", "default": False}},
        },
    },
]

RESOURCES_CATALOG = [
    {"uri": "wuhan://rag/status", "name": "武汉 RAG 知识库实时状态", "mimeType": "application/json"},
    {"uri": "wuhan://city/live_pulse", "name": "武汉实时动态城市脉搏（路况/天气/AQI/限行）", "mimeType": "application/json"},
    *[
        {"uri": f"wuhan://zones/{z}/places", "name": f"武汉片区实体清单：{label}", "mimeType": "application/json"}
        for z, label in ZONE_LABELS.items()
    ],
    {"uri": "wuhan://users/default/memory", "name": "默认用户跨会话情景记忆", "mimeType": "application/json"},
]

PROMPTS_CATALOG = [
    {
        "name": "wuhan_itinerary_brief",
        "description": "生成符合武汉三镇片区聚类、反特种兵节奏与预算分档的行程规划提示词。",
        "arguments": [
            {"name": "days", "description": "天数（1-5）", "required": True},
            {"name": "budget", "description": "总预算（人民币）", "required": False},
            {"name": "preferences", "description": "偏好与人群构成", "required": False},
        ],
    }
]


def _check_auth(authorization: str | None) -> None:
    expected = (os.getenv("CITY_MCP_AUTH_TOKEN") or "").strip()
    if not expected:
        return
    token = (authorization or "").removeprefix("Bearer ").strip()
    if token != expected:
        raise HTTPException(401, "MCP 访问令牌无效")


def _wuhan_restriction(target_date_str: str | None = None) -> dict[str, Any]:
    china_now = datetime.now(timezone(timedelta(hours=8)))
    if target_date_str:
        try:
            d = date.fromisoformat(target_date_str[:10])
        except ValueError:
            d = china_now.date()
    else:
        d = china_now.date()
    is_odd = (d.day % 2) == 1
    return {
        "date": d.isoformat(),
        "bridges": ["武汉长江大桥", "江汉桥"],
        "window": "07:00-22:00",
        "allowed": "单号尾号通行（1/3/5/7/9）" if is_odd else "双号尾号通行（0/2/4/6/8）",
        "restricted": "双号尾号限行" if is_odd else "单号尾号限行",
        "source": "武汉交警常态化单双号规则（以实时公告为准）",
    }


def _read_traffic_districts(district_filter: str = "") -> dict[str, Any]:
    path = ROOT / "mock" / "Wuhan_districts.json"
    if not path.exists():
        return {"source": "本地演示路况", "districts": [], "note": "未找到 mock/Wuhan_districts.json"}
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = []
    for feat in raw.get("features", []):
        props = feat.get("properties") or {}
        name = str(props.get("name") or "")
        if district_filter and district_filter not in name:
            continue
        idx = props.get("congestionIndex", props.get("traffic_index"))
        items.append({"district": name, "congestionIndex": idx, "status": props.get("status", "正常")})
    items.sort(key=lambda x: -(x["congestionIndex"] or 0))
    return {"source": "本地演示路况数据", "count": len(items), "districts": items[:13]}


async def _execute_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    rag = get_rag_engine()
    with trace_span(f"mcp.tool.{name}", {"tool": name}):
        if name == "wuhan_rag_search":
            hits = await rag.search(
                str(args.get("query") or ""),
                "武汉市",
                domain=args.get("domain"),
                zone=args.get("zone"),
                top_k=int(args.get("topK") or 5),
                client=_http_client,
            )
            return {"mode": hits[0]["mode"] if hits else "empty", "count": len(hits), "results": hits}

        if name == "wuhan_nearby_places":
            items = rag.search_nearby_places(
                float(args["lng"]),
                float(args["lat"]),
                category=str(args.get("category") or "food"),
                radius_m=int(args.get("radiusM") or 2000),
                min_price=args.get("minPrice"),
                max_price=args.get("maxPrice"),
                target_price=args.get("targetPrice"),
                limit=int(args.get("limit") or 6),
            )
            return {"count": len(items), "results": items}

        if name == "agent_memory_get":
            uid = str(args.get("userId") or args.get("syncId") or "default")
            memories = await rag.recall_user_memories(
                str(args.get("query") or ""),
                user_id=uid,
                city="武汉市",
                top_k=int(args.get("topK") or 6),
                client=_http_client,
            )
            return {"userId": uid, "memories": memories}

        if name == "agent_memory_save":
            uid = str(args.get("userId") or args.get("syncId") or "default")
            content = str(args.get("content") or "").strip()
            if not content and isinstance(args.get("memory"), dict):
                prof = args["memory"].get("profile") or {}
                bits = [f"{k}:{v}" for k, v in prof.items() if v and k in {"home", "work", "preferredMode"}]
                content = "用户画像同步：" + ("，".join(bits) if bits else "已保存偏好")
            saved = await rag.add_user_memory(
                content or "已同步用户偏好",
                user_id=uid,
                city="武汉市",
                kind=str(args.get("kind") or "preference"),
                client=_http_client,
            )
            return {"saved": True, "memory": saved}

        if name == "government_service_search":
            hits = await rag.search(
                str(args.get("query") or "官方 预约 限行"),
                "武汉市",
                top_k=int(args.get("topK") or 5),
                client=_http_client,
            )
            official_first = sorted(hits, key=lambda h: (h.get("sourceTier") != "official", -h.get("score", 0)))
            return {"count": len(official_first), "results": official_first}

        if name == "realtime_traffic":
            pulse = await fetch_live_city_pulse(client=_http_client)
            if pulse.get("realtime"):
                q = str(args.get("district") or "").strip()
                corridors = pulse["traffic"]["corridors"]
                if q:
                    filtered = [c for c in corridors if q in c.get("name", "") or q in c.get("zone", "")]
                    corridors = filtered or corridors
                return {
                    "source": "amap_live_tmcs",
                    "realtime": True,
                    "fetchedAt": pulse["fetchedAt"],
                    "cityAvgCongestionIndex": pulse["traffic"]["cityAvgCongestionIndex"],
                    "cityAvgSpeedKmh": pulse["traffic"]["cityAvgSpeedKmh"],
                    "corridors": corridors,
                }
            return _read_traffic_districts(str(args.get("district") or ""))

        if name == "wuhan_traffic_restriction":
            return _wuhan_restriction(args.get("date"))

        if name == "wuhan_route_corridor_search":
            return await route_corridor_search(
                str(args.get("origin") or ""),
                str(args.get("destination") or ""),
                mode=str(args.get("mode") or "driving"),
                category=args.get("category"),
                buffer_m=int(args.get("bufferM") or 800),
                max_price=args.get("maxPrice"),
                reservation_free_only=bool(args.get("reservationFreeOnly")),
                limit=int(args.get("limit") or 6),
                rag=rag,
                client=_http_client,
            )

        if name == "wuhan_isochrone_reachable":
            return await isochrone_reachable_search(
                str(args.get("anchor") or ""),
                max_minutes=int(args.get("maxMinutes") or 30),
                mode=str(args.get("mode") or "transit"),
                category=args.get("category"),
                max_price=args.get("maxPrice"),
                reservation_free_only=bool(args.get("reservationFreeOnly")),
                limit=int(args.get("limit") or 6),
                rag=rag,
                client=_http_client,
            )

        if name == "wuhan_live_city_pulse":
            return await fetch_live_city_pulse(force_refresh=bool(args.get("forceRefresh")), client=_http_client)

        raise ValueError(f"未知 MCP 工具：{name}")


async def _read_resource(uri: str) -> dict[str, Any]:
    rag = get_rag_engine()
    if uri == "wuhan://rag/status":
        return rag.status()
    if uri == "wuhan://city/live_pulse":
        return await fetch_live_city_pulse(client=_http_client)
    m_zone = re.match(r"^wuhan://zones/([a-z_]+)/places$", uri)
    if m_zone:
        zone = m_zone.group(1)
        rag.ensure_loaded_sync()
        items = [
            {
                "id": p["id"], "name": p["canonicalName"], "category": p["category"],
                "subType": p["subType"], "price": p["ticketPrice"], "sourceTier": p["sourceTier"],
            }
            for p in rag._places_by_city.get("武汉", [])
            if p["zone"] == zone
        ]
        return {"zone": zone, "zoneLabel": ZONE_LABELS.get(zone, zone), "count": len(items), "places": items[:60]}
    m_user = re.match(r"^wuhan://users/([^/]+)/memory$", uri)
    if m_user:
        uid = m_user.group(1)
        mems = await rag.recall_user_memories("", user_id=uid, city="武汉市", top_k=20, client=_http_client)
        return {"userId": uid, "count": len(mems), "memories": mems}
    raise ValueError(f"未找到资源：{uri}")


def _rpc_ok(rpc_id: Any, result: dict[str, Any], headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": result}, headers=headers or {})


def _rpc_err(rpc_id: Any, code: int, message: str, status_code: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}, status_code=status_code)


@app.get("/health")
async def mcp_health():
    return {"status": "ok", "server": SERVER_INFO, "protocol": PROTOCOL_VERSION, "tools": len(TOOLS_CATALOG)}


@app.post("/mcp")
async def mcp_endpoint(
    request: Request,
    authorization: str | None = Header(default=None),
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
):
    _check_auth(authorization)
    try:
        body = await request.json()
    except ValueError:
        return _rpc_err(None, -32700, "Invalid JSON", status_code=400)

    method = body.get("method")
    rpc_id = body.get("id")
    params = body.get("params") or {}

    if method == "initialize":
        sid = uuid.uuid4().hex
        _sessions.add(sid)
        if len(_sessions) > 500:
            _sessions.pop()
        return _rpc_ok(
            rpc_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": SERVER_INFO,
            },
            headers={"Mcp-Session-Id": sid},
        )

    if method == "notifications/initialized":
        return JSONResponse({"ok": True}, status_code=202)

    if mcp_session_id and mcp_session_id not in _sessions:
        return _rpc_err(rpc_id, -32001, "MCP session expired", status_code=404)

    if method == "tools/list":
        return _rpc_ok(rpc_id, {"tools": TOOLS_CATALOG})

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            data = await _execute_tool(tool_name, tool_args)
            return _rpc_ok(
                rpc_id,
                {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                    "structuredContent": data,
                    "isError": False,
                },
            )
        except Exception as exc:
            return _rpc_err(rpc_id, -32602, str(exc))

    if method == "resources/list":
        return _rpc_ok(rpc_id, {"resources": RESOURCES_CATALOG})

    if method == "resources/read":
        uri = str(params.get("uri") or "")
        try:
            data = await _read_resource(uri)
            return _rpc_ok(
                rpc_id,
                {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, ensure_ascii=False)}]},
            )
        except Exception as exc:
            return _rpc_err(rpc_id, -32602, str(exc))

    if method == "prompts/list":
        return _rpc_ok(rpc_id, {"prompts": PROMPTS_CATALOG})

    if method == "prompts/get":
        name = str(params.get("name") or "")
        p_args = params.get("arguments") or {}
        if name != "wuhan_itinerary_brief":
            return _rpc_err(rpc_id, -32602, f"未知 Prompt：{name}")
        days = p_args.get("days", 2)
        budget = p_args.get("budget", "不限")
        prefs = p_args.get("preferences", "人文历史与本地美食")
        text = (
            f"请为武汉市规划 {days} 天行程，总预算 {budget}，偏好：{prefs}。"
            "要求：按武昌古城/东湖文博/汉口江岸/汉阳江滩同片区聚类，不混排黄陂远郊，避开闭馆日与非正餐茶饮食堂，按预算匹配餐厅与酒店档次。"
        )
        return _rpc_ok(
            rpc_id,
            {"description": PROMPTS_CATALOG[0]["description"], "messages": [{"role": "user", "content": {"type": "text", "text": text}}]},
        )

    return _rpc_err(rpc_id, -32601, f"Unsupported method: {method}")
