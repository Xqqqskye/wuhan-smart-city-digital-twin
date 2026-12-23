"""Unified Single-Runtime Supervisor StateGraph for Wuhan City Agent.

Consolidates ALL 4 specialist agents (`commute_agent`, `map_agent`,
`city_intel_agent`, `itinerary_agent`) onto ONE Python StateGraph +
SQLiteCheckpointer runtime sharing:
- 5-table Spatial-Temporal Hybrid RAG (`server/rag.py`)
- Unified SQLite User Memory (`user_memory_items`)
- Shared Multi-Agent Critic, Commute Constraint Auditor & Grounding Guardrail (`server/critic.py`)
- Shared OpenTelemetry + Local Ring-Buffer Tracing (`server/telemetry.py`)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import httpx

from server.context_engineering import (
    build_kv_cache_friendly_messages,
    canonicalize_tool_schemas,
    extract_pinned_constraints,
    get_artifact_store,
    offload_tool_results,
)
from server.critic import audit_commute_constraints, evaluate_chat_grounding
from server.rag import LocalHybridRAG, get_rag_engine
from server.sandbox import run_python_calc_sandbox
from server.spatial import fetch_live_city_pulse, isochrone_reachable_search, route_corridor_search
from server.state_graph import END, SQLiteCheckpointer, StateGraph
from server.telemetry import trace_span

logger = logging.getLogger("travel.supervisor")

# Upstream LLM timeouts. One flat `timeout=35` applied to connect/read/pool alike, so a stalled DashScope
# connection hung the whole turn for 35s - exactly the browser's abort window - and users only saw a generic
# "timeout". Fail fast on connect / first-token stalls and retry once while nothing has been emitted yet.
QWEN_STREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=18.0, write=10.0, pool=5.0)
QWEN_CALL_TIMEOUT = httpx.Timeout(connect=5.0, read=25.0, write=10.0, pool=5.0)
_STALL_ERRORS = (httpx.ConnectTimeout, httpx.ConnectError, httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError)
_CONNECT_ERRORS = (httpx.ConnectTimeout, httpx.ConnectError)
_PROGRESS_STUB_RE = re.compile(r"^正在(?:为你|为您|执行[：:]?|查询|规划|生成|搜索)")

# Chat-history budget. The model imitates what it sees: replaying 20 long past answers made it emit 351 tokens
# (8.8s) instead of 63 (2.3s) for the same question, and replaying `"正在执行：..."` progress stubs caused the
# model to imitate them as plain text with zero tool calls. Long-term facts live in memory/RAG, not raw transcript.
HISTORY_MAX_MESSAGES = 8
HISTORY_ASSISTANT_MAX_CHARS = 600
HISTORY_USER_MAX_CHARS = 2000


def compact_history(raw_messages: list[Any]) -> list[dict[str, str]]:
    """Keep the recent turns only; drop progress stubs, shorten past assistant answers, never the latest user request."""
    valid = [
        m for m in raw_messages
        if isinstance(m, dict)
        and m.get("role") in {"user", "assistant"}
        and isinstance(m.get("content"), str)
        and not (m.get("role") == "assistant" and _PROGRESS_STUB_RE.match(m["content"].strip()))
    ][-HISTORY_MAX_MESSAGES:]
    last_user_idx = max((i for i, m in enumerate(valid) if m["role"] == "user"), default=-1)
    compact: list[dict[str, str]] = []
    for i, m in enumerate(valid):
        text = m["content"].strip()
        if i == last_user_idx:
            limit = 5000
        elif m["role"] == "assistant":
            limit = HISTORY_ASSISTANT_MAX_CHARS
        else:
            limit = HISTORY_USER_MAX_CHARS
        if len(text) > limit:
            text = text[:limit].rstrip() + "…"
        compact.append({"role": m["role"], "content": text})
    return compact


_LLM_POOL_CLIENTS: dict[int, httpx.AsyncClient] = {}


def _new_http_client(timeout: httpx.Timeout) -> httpx.AsyncClient:
    """Factory seam so tests can inject an `httpx.MockTransport`."""
    return httpx.AsyncClient(
        timeout=timeout,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=60.0),
    )


def _get_persistent_llm_client(timeout: httpx.Timeout) -> tuple[httpx.AsyncClient, bool]:
    """Reuse a keep-alive AsyncClient per event loop to avoid ~700ms TLS handshakes on every turn.
    Falls back to per-call `_new_http_client` when tests monkeypatch `_new_http_client`."""
    if _new_http_client.__module__ != __name__ or getattr(_new_http_client, "__qualname__", "") != "_new_http_client":
        return _new_http_client(timeout), True
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return _new_http_client(timeout), True
    client = _LLM_POOL_CLIENTS.get(loop_id)
    if client is None or client.is_closed:
        client = _new_http_client(timeout)
        _LLM_POOL_CLIENTS[loop_id] = client
    return client, False

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_AGENT_CHECKPOINT_DB = BASE_DIR / "agent_checkpoints.db"

_SUPERVISOR_CHECKPOINTER: SQLiteCheckpointer | None = None


def get_supervisor_checkpointer() -> SQLiteCheckpointer:
    global _SUPERVISOR_CHECKPOINTER
    if _SUPERVISOR_CHECKPOINTER is None:
        db_path = os.getenv("AGENT_CHECKPOINT_DB") or str(DEFAULT_AGENT_CHECKPOINT_DB)
        _SUPERVISOR_CHECKPOINTER = SQLiteCheckpointer(db_path)
    return _SUPERVISOR_CHECKPOINTER


def set_supervisor_checkpointer(cp: SQLiteCheckpointer | None) -> None:
    global _SUPERVISOR_CHECKPOINTER
    _SUPERVISOR_CHECKPOINTER = cp


def _bj_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=8)


def _clamp_text(value: Any, max_len: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:max_len]


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Tool Catalog & Specialist Definitions (Balanced 4-Agent Architecture)
# ---------------------------------------------------------------------------

TOOL_LABELS: dict[str, str] = {
    "enter_city": "进入武汉视图",
    "show_globe": "返回地球视图",
    "fly_to": "定位地点",
    "highlight_places": "地图批量标点高亮",
    "set_map_style": "切换底图样式",
    "toggle_3d": "开关三维建筑",
    "set_view": "切换地图视角",
    "show_facilities": "显示出行设施",
    "toggle_traffic_layer": "切换路况拥堵图层",
    "plan_trip": "规划并比较路线",
    "navigate": "多站路径导航",
    "search_place": "搜索真实地点",
    "clear_route": "清除当前路线",
    "open_tool": "打开地图工具",
    "plan_itinerary": "生成多日行程骨架",
    "confirm_itinerary": "确认骨架并算路校验",
    "replace_itinerary_stop": "替换行程地点",
    "delay_itinerary": "延误后重排剩余行程",
    "query_weather": "查询武汉天气",
    "query_air_quality": "查询实时空气质量",
    "query_restriction": "查询车辆限行规则",
    "query_traffic": "读取区域路况图层",
    "query_city_web": "联网检索城市情报",
    "update_memory": "更新用户画像记忆",
    "evaluate_site_selection": "执行空间选址与ROI精算",
    "python_calc_sandbox": "执行安全 Python 财务/空间精算",
    "read_artifact": "按节读取落盘 Artifact 明细",
    "call_external_tool": "调用外部 MCP 服务",
}

# Tool Ecosystem Governance: explicit side-effect classification, idempotency & dry-run matrix
TOOL_GOVERNANCE: dict[str, dict[str, Any]] = {
    "enter_city": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "show_globe": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "fly_to": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "highlight_places": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "set_map_style": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "toggle_3d": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "set_view": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "show_facilities": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "toggle_traffic_layer": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "open_tool": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "search_place": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "plan_trip": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "navigate": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "clear_route": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": False},
    "plan_itinerary": {"sideEffect": "write_reversible", "idempotencyRequired": False, "dryRunSupported": True},
    "confirm_itinerary": {"sideEffect": "write_irreversible", "idempotencyRequired": True, "dryRunSupported": True},
    "replace_itinerary_stop": {"sideEffect": "write_reversible", "idempotencyRequired": True, "dryRunSupported": True},
    "delay_itinerary": {"sideEffect": "write_reversible", "idempotencyRequired": True, "dryRunSupported": True},
    "query_weather": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "query_air_quality": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "query_restriction": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "query_traffic": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "query_city_web": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "update_memory": {"sideEffect": "write_reversible", "idempotencyRequired": True, "dryRunSupported": False},
    "evaluate_site_selection": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": True},
    "python_calc_sandbox": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "read_artifact": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
    "call_external_tool": {"sideEffect": "read_only", "idempotencyRequired": False, "dryRunSupported": False},
}

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "enter_city": {
        "type": "function",
        "function": {
            "name": "enter_city",
            "description": "从地球视角进入武汉市三维城市视图。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "show_globe": {
        "type": "function",
        "function": {
            "name": "show_globe",
            "description": "从城市视图返回全球地球视角。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "fly_to": {
        "type": "function",
        "function": {
            "name": "fly_to",
            "description": "将地图视角定位到武汉市指定地点或地标。",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "地点名称，如黄鹤楼、武汉大学"}},
                "required": ["query"],
            },
        },
    },
    "highlight_places": {
        "type": "function",
        "function": {
            "name": "highlight_places",
            "description": "在武汉三维地图上批量高亮标出多个真实空间检索点位并自动缩放视野（用于片区推荐、沿线发现、景点与美食对比可视化）。坐标必须使用上下文提供的真实 gcj 经纬度。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "本次空间标点主题，如「武昌核心免预约景点」"},
                    "places": {
                        "type": "array",
                        "description": "要标出的点位列表（最多 8 个）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "lng": {"type": "number"},
                                "lat": {"type": "number"},
                                "category": {"type": "string", "enum": ["attraction", "food", "hotel", "other"]},
                                "summary": {"type": "string"},
                            },
                            "required": ["name", "lng", "lat"],
                        },
                    },
                },
                "required": ["places"],
            },
        },
    },
    "set_map_style": {
        "type": "function",
        "function": {
            "name": "set_map_style",
            "description": "切换 Mapbox 底图样式。",
            "parameters": {
                "type": "object",
                "properties": {
                    "styleId": {
                        "type": "string",
                        "enum": [
                            "standard", "standard-satellite", "streets-v12", "outdoors-v12",
                            "dark-v11", "light-v11", "navigation-day-v1", "navigation-night-v1",
                        ],
                    }
                },
                "required": ["styleId"],
            },
        },
    },
    "toggle_3d": {
        "type": "function",
        "function": {
            "name": "toggle_3d",
            "description": "开启或关闭三维建筑模型。",
            "parameters": {
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
                "required": ["enabled"],
            },
        },
    },
    "set_view": {
        "type": "function",
        "function": {
            "name": "set_view",
            "description": "切换预设相机视角。",
            "parameters": {
                "type": "object",
                "properties": {"preset": {"type": "string", "enum": ["overview", "top", "skyline"]}},
                "required": ["preset"],
            },
        },
    },
    "show_facilities": {
        "type": "function",
        "function": {
            "name": "show_facilities",
            "description": "在地图上加载停车场或充电站设施图层。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kinds": {"type": "array", "items": {"type": "string", "enum": ["parking", "charging"]}}
                },
                "required": ["kinds"],
            },
        },
    },
    "toggle_traffic_layer": {
        "type": "function",
        "function": {
            "name": "toggle_traffic_layer",
            "description": "在地图上显示或隐藏武汉各区拥堵指数图层（districts）或 Mapbox 实时交通路况图层（realtime）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "layer": {"type": "string", "enum": ["districts", "realtime", "both"]},
                    "enabled": {"type": "boolean"},
                },
                "required": ["layer", "enabled"],
            },
        },
    },
    "open_tool": {
        "type": "function",
        "function": {
            "name": "open_tool",
            "description": "仅在用户明确要求打开路线或绘图工具面板时调用。",
            "parameters": {
                "type": "object",
                "properties": {"tool": {"type": "string", "enum": ["route", "draw"]}},
                "required": ["tool"],
            },
        },
    },
    "plan_trip": {
        "type": "function",
        "function": {
            "name": "plan_trip",
            "description": "点到点路线规划、多方式耗时/费用比较并同步到地图。缺起终点时不要调用，先追问。最经济/最省钱对应 preference=cheapest，未指定方式用 mode=auto。",
            "parameters": {
                "type": "object",
                "properties": {
                    "origin": {"type": "string"},
                    "destination": {"type": "string"},
                    "departureDate": {"type": "string"},
                    "departureTime": {"type": "string"},
                    "mode": {"type": "string", "enum": ["auto", "driving", "transit", "walking", "bicycling"]},
                    "preference": {"type": "string", "enum": ["balanced", "fastest", "less-walk", "cheapest"]},
                },
                "required": ["origin", "destination"],
            },
        },
    },
    "navigate": {
        "type": "function",
        "function": {
            "name": "navigate",
            "description": "带经停点的多站驾车导航（如途径充电桩/加油站再前往目的地）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "origin": {"type": "string"},
                    "destination": {"type": "string"},
                    "waypoints": {"type": "array", "items": {"type": "string"}},
                    "mode": {"type": "string", "enum": ["driving", "walking", "bicycling"]},
                },
                "required": ["origin", "destination"],
            },
        },
    },
    "search_place": {
        "type": "function",
        "function": {
            "name": "search_place",
            "description": "搜索武汉真实地点/POI（如充电桩、停车场、地铁站、景点）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "near": {"type": "string"},
                },
                "required": ["query"],
            },
        },
    },
    "clear_route": {
        "type": "function",
        "function": {
            "name": "clear_route",
            "description": "清除地图上的当前单次路线。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "plan_itinerary": {
        "type": "function",
        "function": {
            "name": "plan_itinerary",
            "description": "启动 1-5 天多日旅游行程骨架规划（需明确目的地、出发日期、天数、人数、预算、节奏与首日出发地）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string"},
                    "startDate": {"type": "string"},
                    "days": {"type": "integer"},
                    "travelers": {"type": "integer"},
                    "budget": {"type": ["number", "null"]},
                    "pace": {"type": "string", "enum": ["relaxed", "moderate", "packed"]},
                    "transport": {"type": "string", "enum": ["transit", "driving", "walking", "bicycling"]},
                    "interests": {"type": "array", "items": {"type": "string"}},
                    "origin": {"type": "string"},
                },
                "required": ["city", "startDate", "days", "travelers", "pace"],
            },
        },
    },
    "confirm_itinerary": {
        "type": "function",
        "function": {
            "name": "confirm_itinerary",
            "description": "在多日行程处于 draft 阶段且用户明确同意骨架后，执行真实路网算路、预算核算与冲突修订。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "replace_itinerary_stop": {
        "type": "function",
        "function": {
            "name": "replace_itinerary_stop",
            "description": "替换当前多日行程中的指定站点。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dayIndex": {"type": "integer"},
                    "placeId": {"type": "string"},
                    "query": {"type": "string"},
                },
                "required": ["dayIndex", "placeId", "query"],
            },
        },
    },
    "delay_itinerary": {
        "type": "function",
        "function": {
            "name": "delay_itinerary",
            "description": "已确认行程发生延误或突发变化时，重排当日剩余站点。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dayIndex": {"type": "integer"},
                    "completedCount": {"type": "integer"},
                    "currentTime": {"type": "string"},
                },
                "required": ["dayIndex", "completedCount", "currentTime"],
            },
        },
    },
    "query_weather": {
        "type": "function",
        "function": {
            "name": "query_weather",
            "description": "查询武汉市实时天气与未来 4 天预报。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "query_air_quality": {
        "type": "function",
        "function": {
            "name": "query_air_quality",
            "description": "查询武汉实时空气质量 AQI 及主要污染物。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "query_restriction": {
        "type": "function",
        "function": {
            "name": "query_restriction",
            "description": "查询武汉长江大桥与江汉桥本周车辆单双号限行规则。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "query_traffic": {
        "type": "function",
        "function": {
            "name": "query_traffic",
            "description": "读取武汉各行政区路况拥堵指数图层数据。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "query_city_web": {
        "type": "function",
        "function": {
            "name": "query_city_web",
            "description": "联网检索武汉最新新闻、热点事件、政务通告或社交媒体公开讨论。",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    "update_memory": {
        "type": "function",
        "function": {
            "name": "update_memory",
            "description": "仅当用户明确要求记住家、公司、常用地点或出行偏好时更新用户长期画像记忆（同步写入本地与 SQLite 统一记忆库）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "home": {"type": "string"},
                    "work": {"type": "string"},
                    "placeName": {"type": "string"},
                    "placeAddress": {"type": "string"},
                    "preferredMode": {"type": "string", "enum": ["driving", "transit", "walking", "bicycling"]},
                    "careWeather": {"type": "boolean"},
                    "careAirQuality": {"type": "boolean"},
                    "careRestriction": {"type": "boolean"},
                },
            },
        },
    },
    "evaluate_site_selection": {
        "type": "function",
        "function": {
            "name": "evaluate_site_selection",
            "description": "执行B端空间商业选址/新能源超充站布点评估：并发采集高德真实竞品、停车场/商圈载体、写字楼/小区/地铁需求代理与实时路况，计算5维评分、三档财务ROI回本周期、硬约束门控与3D地图辐射圈，并打开空间选址决策工作台。",
            "parameters": {
                "type": "object",
                "properties": {
                    "scenario": {"type": "string", "enum": ["ev_charging", "coffee_retail"], "description": "ev_charging=新能源超充站布点；coffee_retail=连锁茶饮/咖啡选址"},
                    "candidates": {"type": "array", "items": {"type": "string"}, "description": "候选武汉板块列表，如 ['光谷软件园','徐东商圈','沌口经开永旺']"},
                    "maxBudgetWan": {"type": "number", "description": "总投资预算上限（万元）"},
                    "maxPaybackMonths": {"type": "number", "description": "静态回本周期上限（月）"},
                    "exclusionRadiusM": {"type": "integer", "description": "竞品排斥半径（米），超充默认800，咖啡默认500"},
                    "maxCompetitorsInRadius": {"type": "integer", "description": "排斥半径内允许的最大竞品数"},
                    "gunCount": {"type": "integer", "description": "超充站枪数（默认12）"},
                    "powerKw": {"type": "integer", "description": "单枪功率kW（默认120）"},
                    "storeAreaSqm": {"type": "integer", "description": "商业门店面积㎡（默认45）"},
                },
            },
        },
    },
    "python_calc_sandbox": {
        "type": "function",
        "function": {
            "name": "python_calc_sandbox",
            "description": "在受限 Python 沙箱中执行确定性财务与空间数学计算（内置 npv、irr、payback_months、compound_growth、haversine_m、math、mean/median，禁止 I/O 与 import）。用于核对复利、租金递增、电价差敏感性、5年NPV/IRR，彻底消除口算误差。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python 计算代码，将最终输出赋给 result 变量"},
                },
                "required": ["code"],
            },
        },
    },
    "read_artifact": {
        "type": "function",
        "function": {
            "name": "read_artifact",
            "description": "按节或关键词按需读取已落盘的大体积工具输出或子代理原始勘察 Artifact（仅在上下文摘要不足时调用）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "artifact_id": {"type": "string", "description": "Artifact 指针 ID，如 art_a1b2c3d4e5"},
                    "section": {"type": "string", "description": "可选章节名或路径，如 spatialProbe.competitors、financial"},
                    "query": {"type": "string", "description": "可选关键词过滤"},
                },
                "required": ["artifact_id"],
            },
        },
    },
    "call_external_tool": {
        "type": "function",
        "function": {
            "name": "call_external_tool",
            "description": "调用服务端已配置的 MCP 外部实时工具（仅限上下文 connectors.tools 中列出的工具名，如 wuhan_rag_search、wuhan_nearby_places、government_service_search、realtime_traffic、wuhan_traffic_restriction）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["tool"],
            },
        },
    },
}


SUB_AGENTS: dict[str, dict[str, Any]] = {
    "siting_agent": {
        "id": "siting_agent",
        "label": "空间选址与投资精算专家",
        "tools": ["evaluate_site_selection", "python_calc_sandbox", "read_artifact", "highlight_places", "fly_to", "query_city_web"],
        "prompt": (
            "你是武汉城市智能体统一状态图下的「空间选址与投资精算专家」（面向 B 端新能源超充站布点与连锁商业门店选址）。\n"
            "职责：当用户提出充电站布点、超充建站、连锁咖啡/茶饮门店选址、竞品排斥分析或投资回本测算时，立即调用 evaluate_site_selection 工具，传入提取出的场景（ev_charging / coffee_retail）、候选板块、预算上限（万元）、回本上限（月）、排斥半径与竞品上限。\n"
            "规则：\n"
            "- 严禁手算或编造 CAPEX、月净现金流、竞品数量或回本周期，一切财务与空间数据必须由 evaluate_site_selection 确定性引擎计算后据实解读。\n"
            "- 若工具返回 decisionMode='unsat'（硬约束冲突无解），必须如实说明冲突账单并引导用户选择松弛方向，绝不强行编造达标方案。\n"
            "- 涉及政策依据时主动引用鄂发改价管〔2024〕77号分时电价与武汉夏季 14:00-17:00 低谷三小时挪移政策，并提醒线下踏勘核验（变压器容量/实际租金）。\n"
            "- 简洁纯中文分段回答，不使用 Markdown 粗体（**）或标题（#）。"
        ),
    },
    "commute_agent": {
        "id": "commute_agent",
        "label": "多约束出行决策专家",
        "tools": ["plan_trip", "navigate", "search_place", "clear_route", "query_weather", "query_traffic", "query_restriction"],
        "prompt": (
            "你是武汉城市智能体统一状态图下的「多约束出行决策专家」。\n"
            "职责：不仅做点到点路线与比价，还会结合系统预注入的「通勤多约束核验结果」（长江大桥/江汉桥限行、目的地闭馆日、需提前预约、跨江风险）与实时天气/路况，给出可执行且防踩坑的出行建议。\n"
            "规则：\n"
            "- 常规点到点出行优先调用 plan_trip；缺起终点先追问；“回家/去公司”优先读取统一记忆中的 home/work。\n"
            "- 如果上下文中的 commuteAudit 提示目的地今日闭馆或需提前预约、或驾车跨江触发单双号限行，必须在回复中明确提醒用户并给出替代建议。\n"
            "- 比较路线时基于真实 trip.options 列出耗时、费用口径与步行距离，严禁把过路费当成驾车总价。\n"
            "- 简洁纯中文分段回答，不使用 Markdown 粗体（**）或标题（#）。"
        ),
    },
    "map_agent": {
        "id": "map_agent",
        "label": "空间探索与三维可视化专家",
        "tools": [
            "highlight_places", "fly_to", "enter_city", "show_globe", "set_map_style",
            "toggle_3d", "set_view", "show_facilities", "toggle_traffic_layer", "open_tool", "search_place",
        ],
        "prompt": (
            "你是武汉城市智能体统一状态图下的「空间探索与三维可视化专家」。\n"
            "职责：不仅操控 3D 地图视角与图层，还依托系统预注入的「空间片区与走廊分析（spatialExplore）」、「沿真实路线缓冲区检索（routeCorridor）」和「真实路网等时圈可达性分析（isochroneReachable）」，主动调用 highlight_places 将真实点位批量高亮标点到 3D 地图上（系统会自动叠加真实路线走廊或等时圈多边形图层）。\n"
            "规则：\n"
            "- 当上下文提供 routeCorridor、isochroneReachable 或 spatialExplore 的真实 gcj 点位时，优先调用 highlight_places 批量标点，并在回复中清晰列出每个点位的距路线米数/真实路网耗时、片区与参考价位。\n"
            "- 仅在用户需要视角变化或查看设施时调用地图操作工具；不编造实时空余车位或充电枪在线状态。\n"
            "- 简洁纯中文分段回答，不使用 Markdown 粗体（**）或标题（#）。"
        ),
    },
    "city_intel_agent": {
        "id": "city_intel_agent",
        "label": "武汉知识与城市情报专家",
        "tools": [
            "query_weather", "query_air_quality", "query_restriction", "query_traffic",
            "toggle_traffic_layer", "query_city_web", "update_memory", "call_external_tool",
        ],
        "prompt": (
            "你是武汉城市智能体统一状态图下的「武汉知识与城市情报专家」。\n"
            "职责：融合本地 5 表时空混合 RAG（1,184 条真实武汉景点/餐厅/酒店、官方闭馆/预约/票价规则）、实时动态城市脉搏 liveCityPulse（高德 5 条通道实时 TMC 拥堵与车速、高德实时天气、Open-Meteo 实时 AQI/降水概率、长江大桥限行）、公开网络热点以及统一 SQLite 用户记忆，给出事实接地的回答。\n"
            "规则：\n"
            "- 当上下文已有 liveCityPulse 实时数据时，直接基于实测通道车速、拥堵级别、实时气温/AQI 与限行规则给结论，并注明数据来源（高德实时 TMC / 高德天气 / Open-Meteo）。\n"
            "- 回答景点门票、闭馆日、预约规则、口碑餐饮、片区玩法时，优先依据上下文预注入的 ragKnowledge 与 mentionedPlaces 事实作答，注明信息来自本地核验知识库，绝不编造与事实冲突的闭馆日或票价。\n"
            "- 询问最新新闻、热点、突发事件或政务通报时，必须调用 query_city_web，并在回答中保留 [1][2] 来源序号。\n"
            "- 仅当用户明确要求记住家、公司、常去地点或出行偏好时调用 update_memory。\n"
            "- 简洁纯中文分段回答，不使用 Markdown 粗体（**）或标题（#）。"
        ),
    },
    "itinerary_agent": {
        "id": "itinerary_agent",
        "label": "多日行程与行中应变专家",
        "tools": ["plan_itinerary", "confirm_itinerary", "replace_itinerary_stop", "delay_itinerary", "query_weather"],
        "prompt": (
            "你是武汉城市智能体统一状态图下的「多日行程与行中应变专家」。\n"
            "职责：负责 1-5 天多日旅游行程骨架规划（对接多日 StateGraph 引擎与 5 维 Rubric 反思）、人工确认后算路校验、局部站点替换以及行中延误重排。\n"
            "规则：\n"
            "- 调用 plan_itinerary 前需明确：目的地、出发日期（用当前北京时间换算“明天”等相对日期）、天数、人数、团队预算（不限填 null）、节奏、首日市内出发地（从首站开始填 \"\"）；缺少任意一项时直接追问。\n"
            "- 仅在 itinerary.phase=draft 且用户明确同意时调用 confirm_itinerary。\n"
            "- replace_itinerary_stop 必须引用当前 itinerary 中未完成站点的真实 placeId；delay_itinerary 仅用于已确认行程。\n"
            "- 简洁纯中文分段回答，不使用 Markdown 粗体（**）或标题（#）。"
        ),
    },
}

ROUTING_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "siting_agent",
        re.compile(
            r"选址|布点|建站|开店|建.{0,6}(?:超充站|充电站|快充站)|"
            r"(?:超充站|充电站|快充站).{0,12}(?:选址|布点|建|投资|回本|评估|对比)|"
            r"投资回收|回本周期|坪效|坪租|竞品排斥|候选板块|单枪|NPV|IRR|沙箱"
        ),
    ),
    (
        "itinerary_agent",
        re.compile(
            r"多日|行程|几日游|一日游|两日游|三日游|四日游|五日游|"
            r"[1-5一二两三四五]天(?:[1-4一二三四]晚)?(?:游|自由行|亲子|深度|攻略|规划|安排)?|"
            r"自由行|旅游规划|骨架|延误|重排|已完成前|第[1-5一二三四五]天|"
            r"换一个景点|换个景点|换家餐厅|换个酒店|把.{0,12}换成|"
            r"替换.{0,10}(?:景点|餐厅|酒店|站点)"
        ),
    ),
    (
        "commute_agent",
        re.compile(
            r"怎么走|怎么去|路线|导航|公交|地铁|驾车|开车|步行|骑行|打车|最省钱|最经济|最便宜|"
            r"少走路|最快|经停|途经|加油站|充电桩|充电站.{0,8}(?:路线|怎么去|导航)|"
            r"比较.{0,8}(?:路线|方案)|这两条|清除路线|回家|去公司|老样子"
        ),
    ),
    (
        "map_agent",
        re.compile(
            r"底图|卫星|暗夜|浅色|三维|3D|视角|天际线|俯视|总览|地球|定位到|飞到|"
            r"看看.{0,8}在哪|停车场图层|充电站图层|显示.{0,6}(?:停车场|充电站)|地图工具|绘图|"
            r"标出来|标点|高亮|片区.{0,8}(?:对比|分布|推荐|探索)|沿线|沿途|顺路.{0,8}(?:景点|美食|餐厅|充电|停车)|"
            r"\d{1,2}\s*分钟.{0,8}(?:可达|能到|以内|圈|去哪)|等时圈|可达圈|"
            r"地图上.{0,8}(?:标|看|显示)"
        ),
    ),
    (
        "city_intel_agent",
        re.compile(
            r"天气|下雨|气温|空气|AQI|PM2\.5|限行|单双号|尾号|路况|拥堵|堵不堵|城市脉搏|热点|新闻|舆情|正在发生|"
            r"政务|通报|微博|小红书|记住|我家|我公司|画像|我的偏好|实时到站|实时车位|"
            r"门票|票价|多少钱|预约|闭馆|开放时间|营业时间|休园|攻略|招牌菜|好吃|推荐.{0,6}(?:美食|餐厅|菜|景点)"
        ),
    ),
]

ROUTER_CLASSIFIER_PROMPT = (
    "你是武汉城市智能体统一主管路由器。请根据用户问题和上下文，从以下 4 个专家中选出 1 到 2 个最合适的 ID：\n"
    "- commute_agent：点到点路线规划、通勤比价、带经停点导航、跨江限行/闭馆出发决策\n"
    "- itinerary_agent：1-5 天多日旅游行程规划、确认骨架、替换站点、行中延误重排\n"
    "- map_agent：3D 地图视角/底图/图层控制、片区空间探索对比、在地图批量标点高亮\n"
    "- city_intel_agent：本地景点门票/预约/闭馆/口碑餐饮知识问答、天气/空气质量/限行/路况/热点新闻、记住用户画像\n"
    "只输出严格 JSON：{\"agents\":[\"...\"]}，不输出解释。"
)

CONTINUATION_PROMPT = (
    "你已收到本轮工具执行结果（JSON）。请结合真实工具结果、本地 RAG 事实与多约束核验结果直接回答用户；"
    "若任务还需要下一步操作，请继续发起对应的 function tool_calls。绝不编造工具未返回的数据。"
)

FINAL_SYNTHESIS_PROMPT = (
    "你已达到本轮工具调用上限。现在禁止再调用任何工具，请直接根据已获得的工具结果、RAG 事实和约束核验，"
    "用简洁纯中文分段给用户最终答复，不要使用 Markdown 粗体（**）或标题（#）。"
)

EMPTY_PROMISE_RE = re.compile(
    r"(?:正在为你|正在为您|正在执行[：:]?|马上为你|马上为您|先为你|先为您|先帮你|立即为你|我去帮你|我先帮你|稍等|好的，我(?:现在|这就|马上))"
    r".{0,24}(?:查询|搜索|检索|规划|定位|切换|打开|查看|获取|对比|比较|加载|标点|执行|路线)"
)

SPATIAL_EXPLORE_RE = re.compile(
    r"片区|武昌|东湖|汉口|江汉路|汉阳|光谷|黄鹤楼|周边|附近|沿线|沿途|顺路|等时圈|可达圈|免预约|对比|标出来|标点|高亮|推荐.{0,8}(?:景点|美食|餐厅|酒店|玩)"
)

CORRIDOR_QUERY_RE = re.compile(
    r"从\s*([\u4e00-\u9fa5A-Za-z0-9]{2,14}?)\s*(?:去|到|至|往)\s*([\u4e00-\u9fa5A-Za-z0-9]{2,14}?)(?:的)?\s*(?:沿线|沿途|顺路)"
)

ISOCHRONE_QUERY_RE = re.compile(
    r"(?:从\s*)?([\u4e00-\u9fa5A-Za-z0-9]{2,14}?)\s*(?:出发)?[，,\s]*(?:坐|乘|开|骑|步行|驾车|公交|地铁|骑行|开车){0,4}\s*(\d{1,2})\s*分钟(?:以内|内)?(?:可达|能到|能去|去哪|圈|的)"
)

LIVE_PULSE_QUERY_RE = re.compile(
    r"实时路况|城市脉搏|现在堵不堵|堵不堵|全城路况|跨江.{0,4}(?:堵|路况|拥堵)|现在.{0,4}(?:天气|空气|路况)"
)

COREF_FOLLOWUP_RE = re.compile(
    r"它|那里|那儿|那家|附近|周边|换地铁|改驾车|坐公交|开车呢|走路呢|骑车呢|离那|那个|那边|那附近"
)


def route_deterministic(
    user_request: str,
    context: dict[str, Any] | None = None,
    tool_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Tier-1 zero-latency deterministic Supervisor router."""
    text = (user_request or "").strip()
    ctx = context or {}
    matched: list[str] = []

    for agent_id, pattern in ROUTING_RULES:
        if pattern.search(text):
            matched.append(agent_id)

    # Siting requests take clean precedence over commute/map when user asks for site selection
    if "siting_agent" in matched:
        matched = ["siting_agent"]

    # Prevent multi-day itinerary requests mentioning "坐公交地铁/开车" from falsely activating commute_agent
    if "itinerary_agent" in matched and "commute_agent" in matched and not re.search(r"从.{1,14}(?:去|到).{1,14}(?:怎么走|怎么去|路线|导航)", text):
        matched = [aid for aid in matched if aid != "commute_agent"]

    # Prevent pure memory-update requests mentioning preferred transit mode ("记住我家...喜欢坐地铁") from pulling commute_agent
    if "city_intel_agent" in matched and "commute_agent" in matched and re.search(r"记住|画像|我的偏好", text) and not re.search(r"从.{1,14}(?:去|到)|怎么走|怎么去|导航|路线", text):
        matched = [aid for aid in matched if aid != "commute_agent"]

    # Prevent isochrone / corridor map exploration ("30分钟地铁可达圈") from pulling commute_agent
    if "map_agent" in matched and "commute_agent" in matched and re.search(r"等时圈|可达圈|\d{1,2}\s*分钟.{0,8}(?:可达|能到|以内|圈)|沿途|沿线|顺路", text) and not re.search(r"怎么走|怎么去|导航|最省钱|少走路|经停", text):
        matched = [aid for aid in matched if aid != "commute_agent"]

    # Prevent map-pinning with reservation filter ("把免预约景点标出来") from pulling city_intel_agent unless asking intel/news/weather
    if "map_agent" in matched and "city_intel_agent" in matched and re.search(r"标出来|标点|地图上|卫星|底图|3D|视角", text) and not re.search(r"天气|空气|AQI|限行|热点|新闻|门票|多少钱|闭馆|记住", text):
        matched = [aid for aid in matched if aid != "city_intel_agent"]

    # Prevent commute_agent requests that only ask restriction/weather/traffic (already inside commute_agent's tools!) from pulling city_intel_agent
    if "commute_agent" in matched and "city_intel_agent" in matched and not re.search(r"热点|新闻|舆情|政务|空气|AQI|门票|多少钱|闭馆|记住|招牌菜|美食|攻略", text):
        matched = [aid for aid in matched if aid != "city_intel_agent"]

    # Context-aware reinforcement
    itinerary = ctx.get("itinerary") if isinstance(ctx, dict) else None
    if itinerary and itinerary.get("phase") == "draft" and re.search(r"确认|可以|就按这个|没问题|开始算路|通过", text):
        if "itinerary_agent" not in matched:
            matched.insert(0, "itinerary_agent")

    # Follow-up continuity from prior tool results
    if not matched and tool_results:
        tool_to_agent = {t: aid for aid, spec in SUB_AGENTS.items() for t in spec["tools"]}
        for tr in reversed(tool_results):
            aid = tool_to_agent.get(tr.get("type", ""))
            if aid and aid not in matched:
                matched.append(aid)

    confident = len(matched) > 0
    selected = matched[:2] if matched else ["city_intel_agent", "commute_agent"]
    return _build_route_bundle(selected, ctx, confident=confident, route_source="rule" if confident else "fallback")


def _build_route_bundle(
    selected_ids: list[str],
    context: dict[str, Any],
    *,
    confident: bool,
    route_source: str,
) -> dict[str, Any]:
    valid = []
    for aid in selected_ids:
        if aid in SUB_AGENTS and aid not in valid:
            valid.append(aid)
    final_ids = valid[:2] if valid else ["city_intel_agent", "commute_agent"]
    agents = [SUB_AGENTS[aid] for aid in final_ids]

    itinerary = context.get("itinerary") if isinstance(context, dict) else None
    connectors = context.get("connectors") if isinstance(context, dict) else None
    mcp_active = bool(connectors and connectors.get("mcpConfigured") and connectors.get("tools"))

    tool_names: list[str] = []
    seen: set[str] = set()
    for agent in agents:
        for tname in agent["tools"]:
            if tname in seen:
                continue
            if tname == "call_external_tool" and not mcp_active:
                continue
            if tname == "confirm_itinerary" and (not itinerary or itinerary.get("phase") != "draft"):
                continue
            if tname == "delay_itinerary" and (not itinerary or itinerary.get("phase") != "confirmed"):
                continue
            if tname == "replace_itinerary_stop" and not itinerary:
                continue
            seen.add(tname)
            tool_names.append(tname)

    tools = canonicalize_tool_schemas([TOOL_SCHEMAS[name] for name in tool_names if name in TOOL_SCHEMAS])
    shared_rule = (
        "\n通用硬性规则：需要实时数据或地图/行程操作时，必须直接发起函数工具调用（tool_calls），"
        "禁止只口头回复“正在为你查询/执行”而不调用工具；最终回复使用简洁纯中文分段，不输出 Markdown 粗体（**）或标题（#）。"
    )
    if len(agents) == 1:
        sys_prompt = agents[0]["prompt"] + shared_rule
    else:
        sys_prompt = (
            f"你是武汉城市智能体统一主管协同模式，当前联合调度【{' + '.join(a['label'] for a in agents)}】。\n"
            + "\n\n".join(a["prompt"] for a in agents)
            + shared_rule
        )

    return {
        "id": "+".join(final_ids),
        "label": " + ".join(a["label"] for a in agents),
        "subAgents": final_ids,
        "tools": tools,
        "toolNames": tool_names,
        "systemPrompt": sys_prompt,
        "confident": confident,
        "routeSource": route_source,
    }


def _normalise_action(name: str, args: dict[str, Any] | None, itinerary: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if name not in TOOL_SCHEMAS:
        return None
    raw = args if isinstance(args, dict) else {}
    clean: dict[str, Any] = {}

    if name == "highlight_places":
        raw_places = raw.get("places")
        if not isinstance(raw_places, list):
            return None
        places = []
        for item in raw_places[:8]:
            if not isinstance(item, dict):
                continue
            pname = _clamp_text(item.get("name"), 80)
            try:
                lng = float(item.get("lng"))
                lat = float(item.get("lat"))
            except (TypeError, ValueError):
                continue
            if not pname or not (112.0 <= lng <= 116.5 and 29.0 <= lat <= 32.0):
                continue
            places.append({
                "name": pname,
                "lng": round(lng, 6),
                "lat": round(lat, 6),
                "category": item.get("category") if item.get("category") in {"attraction", "food", "hotel", "other"} else "other",
                "summary": _clamp_text(item.get("summary"), 160),
            })
        if not places:
            return None
        clean = {"title": _clamp_text(raw.get("title"), 60) or "武汉空间检索点位", "places": places}
    elif name == "evaluate_site_selection":
        scenario = "coffee_retail" if raw.get("scenario") == "coffee_retail" else "ev_charging"
        cands = raw.get("candidates")
        if isinstance(cands, str):
            cands = [x.strip() for x in cands.replace("，", ",").replace("、", ",").split(",") if x.strip()]
        elif isinstance(cands, list):
            cands = [_clamp_text(x, 40) for x in cands if str(x).strip()]
        else:
            cands = []
        clean = {"scenario": scenario}
        if cands:
            clean["candidates"] = cands[:5]
        for k in ("maxBudgetWan", "maxPaybackMonths", "exclusionRadiusM", "maxCompetitorsInRadius", "gunCount", "powerKw", "storeAreaSqm"):
            if raw.get(k) is not None:
                try:
                    clean[k] = float(raw[k]) if k in ("maxBudgetWan", "maxPaybackMonths") else int(raw[k])
                except (TypeError, ValueError):
                    pass
    elif name == "python_calc_sandbox":
        code = _clamp_text(raw.get("code"), 3000)
        if not code:
            return None
        clean = {"code": code}
    elif name == "read_artifact":
        art_id = _clamp_text(raw.get("artifact_id") or raw.get("artifactId"), 48)
        if not art_id:
            return None
        clean = {
            "artifact_id": art_id,
            "section": _clamp_text(raw.get("section"), 100),
            "query": _clamp_text(raw.get("query"), 80),
        }
    elif name == "confirm_itinerary":
        if not itinerary or itinerary.get("phase") != "draft":
            return None
    elif name == "delay_itinerary":
        if not itinerary or itinerary.get("phase") != "confirmed":
            return None
        clean = dict(raw)
    elif name == "replace_itinerary_stop":
        if not itinerary:
            return None
        clean = dict(raw)
    else:
        clean = dict(raw)

    return {"type": name, "label": TOOL_LABELS.get(name, name), "args": clean}


def parse_llm_tool_response(
    message: dict[str, Any],
    *,
    itinerary: dict[str, Any] | None = None,
    allow_actions: bool = True,
) -> dict[str, Any]:
    content = _clamp_text(message.get("content") or "", 6000)
    raw_calls = message.get("tool_calls") or []
    actions: list[dict[str, Any]] = []
    if allow_actions and isinstance(raw_calls, list):
        for tc in raw_calls[:6]:
            fn = tc.get("function") if isinstance(tc, dict) else None
            if not isinstance(fn, dict):
                continue
            tname = str(fn.get("name") or "").strip()
            raw_args = fn.get("arguments")
            parsed_args: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                except Exception:
                    parsed_args = _extract_json_object(raw_args) or {}
            action = _normalise_action(tname, parsed_args, itinerary)
            if action:
                actions.append(action)

    if actions and not content:
        labels = "、".join(a["label"] for a in actions[:3])
        content = f"正在执行：{labels}。"

    mode = "tools" if actions else "answer"
    return {
        "content": content,
        "actions": actions,
        "plan": [a["label"] for a in actions],
        "mode": mode,
    }


def is_empty_promise(response: dict[str, Any], *, has_tools: bool, has_tool_results: bool) -> bool:
    if not has_tools or has_tool_results:
        return False
    if response.get("actions"):
        return False
    text = (response.get("content") or "").strip()
    return bool(text and len(text) <= 120 and EMPTY_PROMISE_RE.search(text))


def _sanitise_context(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("map", "route", "facilities", "trip", "itinerary", "memory", "connectors", "city", "performanceMode"):
        if key in raw and raw[key] is not None:
            out[key] = raw[key]
    return out


# ---------------------------------------------------------------------------
# Unified Supervisor StateGraph Runner
# ---------------------------------------------------------------------------

class UnifiedCitySupervisor:
    """Single Python Supervisor StateGraph unifying all 4 city agents."""

    def __init__(
        self,
        *,
        rag: LocalHybridRAG | None = None,
        checkpointer: SQLiteCheckpointer | None = None,
        llm_call_fn: Callable[..., Any] | None = None,
        llm_stream_fn: Callable[..., Any] | None = None,
        classifier_fn: Callable[..., Any] | None = None,
    ):
        self.rag = rag or get_rag_engine()
        self.checkpointer = checkpointer or get_supervisor_checkpointer()
        self._custom_llm_call = llm_call_fn
        self._custom_llm_stream = llm_stream_fn
        self._custom_classifier = classifier_fn
        self.graph = self._compile_graph()

    def _api_config(self) -> tuple[str, str, str, str]:
        api_key = (os.getenv("DASHSCOPE_API_KEY") or os.getenv("QWEN_API_KEY") or "").strip()
        api_base = (os.getenv("QWEN_API_BASE") or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
        model = (os.getenv("QWEN_MODEL") or "qwen-plus").strip()
        router_model = (os.getenv("QWEN_ROUTER_MODEL") or model).strip()
        return api_key, api_base, model, router_model

    async def _classify_intent_llm(self, user_request: str, context: dict[str, Any]) -> list[str] | None:
        if self._custom_classifier is not None:
            res = self._custom_classifier(user_request, context)
            return await res if asyncio.iscoroutine(res) else res
        api_key, api_base, _, router_model = self._api_config()
        if not api_key:
            return None
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(
                    f"{api_base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": router_model,
                        "temperature": 0,
                        "max_tokens": 80,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": ROUTER_CLASSIFIER_PROMPT},
                            {
                                "role": "user",
                                "content": json.dumps(
                                    {
                                        "query": _clamp_text(user_request, 240),
                                        "hasTrip": bool(context.get("trip")),
                                        "itineraryPhase": (context.get("itinerary") or {}).get("phase"),
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        ],
                    },
                )
            if resp.status_code != 200:
                return None
            content = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
            parsed = _extract_json_object(content)
            return parsed.get("agents") if isinstance(parsed, dict) and isinstance(parsed.get("agents"), list) else None
        except Exception as exc:
            logger.warning("LLM router call failed, falling back to rule routing: %r", exc)
            return None

    async def _call_qwen_once(
        self,
        *,
        system_messages: list[dict[str, str]],
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]],
        final_synthesis: bool,
        tool_choice: str = "auto",
    ) -> dict[str, Any]:
        if self._custom_llm_call is not None:
            res = self._custom_llm_call(
                system_messages=system_messages,
                messages=messages,
                tools=tools,
                final_synthesis=final_synthesis,
                tool_choice=tool_choice,
            )
            return await res if asyncio.iscoroutine(res) else res

        api_key, api_base, model, _ = self._api_config()
        if not api_key:
            return {"ok": False, "error": "Qwen 尚未配置，请在 .env.local 中设置 DASHSCOPE_API_KEY"}
        use_tools = (not final_synthesis) and bool(tools)
        payload: dict[str, Any] = {
            "model": model,
            "messages": [*system_messages, *messages],
            "temperature": 0.2 if final_synthesis else 0.3,
            "max_tokens": 1200,
            "enable_thinking": False,
        }
        if use_tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
            payload["parallel_tool_calls"] = True
        resp = None
        for attempt in range(2):
            client, should_close = _get_persistent_llm_client(QWEN_CALL_TIMEOUT)
            try:
                resp = await client.post(
                    f"{api_base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=QWEN_CALL_TIMEOUT,
                )
                break
            except _CONNECT_ERRORS as exc:
                if attempt == 0:
                    logger.warning("Qwen call could not connect (%s); retrying once", type(exc).__name__)
                    continue
                return {"ok": False, "error": f"Qwen 连接超时（{type(exc).__name__}），请稍后重试"}
            except Exception as exc:
                return {"ok": False, "error": f"Qwen 请求失败：{exc!r}"}
            finally:
                if should_close:
                    await client.aclose()
        try:
            data = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                return {"ok": False, "error": data.get("error", {}).get("message") or f"Qwen 返回 {resp.status_code}"}
            return {
                "ok": True,
                "message": data.get("choices", [{}])[0].get("message", {}),
                "usage": data.get("usage"),
            }
        except Exception as exc:
            return {"ok": False, "error": f"Qwen 响应解析失败：{exc!r}"}

    async def _call_qwen_stream(
        self,
        *,
        system_messages: list[dict[str, str]],
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]],
        final_synthesis: bool,
        on_delta: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        if self._custom_llm_stream is not None:
            res = self._custom_llm_stream(
                system_messages=system_messages,
                messages=messages,
                tools=tools,
                final_synthesis=final_synthesis,
                on_delta=on_delta,
            )
            return await res if asyncio.iscoroutine(res) else res
        if self._custom_llm_call is not None:
            result = await self._call_qwen_once(
                system_messages=system_messages,
                messages=messages,
                tools=tools,
                final_synthesis=final_synthesis,
            )
            if result.get("ok") and on_delta and result.get("message", {}).get("content"):
                maybe = on_delta(result["message"]["content"])
                if asyncio.iscoroutine(maybe):
                    await maybe
            return result

        api_key, api_base, model, _ = self._api_config()
        if not api_key:
            return {"ok": False, "error": "Qwen 尚未配置，请在 .env.local 中设置 DASHSCOPE_API_KEY"}
        use_tools = (not final_synthesis) and bool(tools)
        payload: dict[str, Any] = {
            "model": model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [*system_messages, *messages],
            "temperature": 0.2 if final_synthesis else 0.3,
            "max_tokens": 1200,
            "enable_thinking": False,
        }
        if use_tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            payload["parallel_tool_calls"] = True

        full_content = ""
        tool_map: dict[int, dict[str, Any]] = {}
        usage = None
        for attempt in range(2):
            received_any = False
            client, should_close = _get_persistent_llm_client(QWEN_STREAM_TIMEOUT)
            try:
                async with client.stream(
                    "POST",
                    f"{api_base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=QWEN_STREAM_TIMEOUT,
                ) as resp:
                    if resp.status_code >= 400:
                        raw_err = (await resp.aread()).decode("utf-8", errors="ignore")
                        try:
                            msg = json.loads(raw_err).get("error", {}).get("message") or "Qwen 流式服务暂不可用"
                        except Exception:
                            msg = "Qwen 流式服务暂不可用"
                        return {"ok": False, "error": msg}

                    async for line in resp.aiter_lines():
                        received_any = True
                        trimmed = line.strip()
                        if not trimmed.startswith("data:"):
                            continue
                        chunk_str = trimmed[5:].strip()
                        if not chunk_str or chunk_str == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(chunk_str)
                        except Exception:
                            continue
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        text_piece = delta.get("content")
                        if isinstance(text_piece, str) and text_piece:
                            full_content += text_piece
                            if on_delta:
                                maybe = on_delta(text_piece)
                                if asyncio.iscoroutine(maybe):
                                    await maybe
                        for tc in delta.get("tool_calls") or []:
                            idx = int(tc.get("index") or 0)
                            entry = tool_map.setdefault(
                                idx,
                                {"id": tc.get("id") or f"call_{idx}", "type": "function", "function": {"name": "", "arguments": ""}},
                            )
                            if tc.get("id"):
                                entry["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                entry["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                entry["function"]["arguments"] += fn["arguments"]
                break
            except _STALL_ERRORS as exc:
                if attempt == 0 and not received_any:
                    logger.warning("Qwen stream stalled before the first byte (%s); retrying once", type(exc).__name__)
                    continue
                return {"ok": False, "error": f"Qwen 流式连接超时或中断（{type(exc).__name__}），请稍后重试"}
            except Exception as exc:
                return {"ok": False, "error": f"Qwen 流式连接失败：{exc!r}"}
            finally:
                if should_close:
                    await client.aclose()

        tool_calls = [tool_map[k] for k in sorted(tool_map.keys())]
        msg_obj: dict[str, Any] = {"content": full_content}
        if tool_calls:
            msg_obj["tool_calls"] = tool_calls
        return {"ok": True, "message": msg_obj, "usage": usage}

    def _compile_graph(self) -> StateGraph:
        g = StateGraph(checkpointer=self.checkpointer)
        g.add_node("supervisor_route", self._node_supervisor_route)
        g.add_node("memory_and_rag_enrich", self._node_memory_and_rag_enrich)
        g.add_node("siting_specialist", self._node_specialist)
        g.add_node("commute_specialist", self._node_specialist)
        g.add_node("map_specialist", self._node_specialist)
        g.add_node("city_intel_specialist", self._node_specialist)
        g.add_node("itinerary_specialist", self._node_specialist)
        g.add_node("coordinated_specialist", self._node_specialist)
        g.add_node("response_critic_guardrail", self._node_response_critic)

        g.set_entry_point("supervisor_route")
        g.add_edge("supervisor_route", "memory_and_rag_enrich")
        g.add_conditional_edges("memory_and_rag_enrich", self._dispatch_specialist)
        for specialist_node in (
            "siting_specialist",
            "commute_specialist",
            "map_specialist",
            "city_intel_specialist",
            "itinerary_specialist",
            "coordinated_specialist",
        ):
            g.add_edge(specialist_node, "response_critic_guardrail")
        g.add_edge("response_critic_guardrail", END)
        return g.compile()

    def _dispatch_specialist(self, state: dict[str, Any]) -> str:
        sub_agents = (state.get("route") or {}).get("subAgents") or ["city_intel_agent"]
        if len(sub_agents) > 1:
            return "coordinated_specialist"
        mapping = {
            "siting_agent": "siting_specialist",
            "commute_agent": "commute_specialist",
            "map_agent": "map_specialist",
            "city_intel_agent": "city_intel_specialist",
            "itinerary_agent": "itinerary_specialist",
        }
        return mapping.get(sub_agents[0], "city_intel_specialist")

    async def _node_supervisor_route(self, state: dict[str, Any]) -> dict[str, Any]:
        trace_id = state.get("traceId")
        user_request = state.get("userRequest", "")
        context = state.get("context") or {}
        tool_results = state.get("toolResults") or []

        with trace_span("supervisor.route", {"query_len": len(user_request)}, trace_id=trace_id) as attrs:
            route = route_deterministic(user_request, context, tool_results)
            if not route["confident"]:
                llm_agents = await self._classify_intent_llm(user_request, context)
                if llm_agents:
                    route = _build_route_bundle(llm_agents, context, confident=True, route_source="llm")
            attrs["route_id"] = route["id"]
            attrs["route_source"] = route["routeSource"]
            attrs["tool_count"] = len(route["tools"])

        on_route = state.get("_on_route")
        if callable(on_route):
            maybe = on_route(route)
            if asyncio.iscoroutine(maybe):
                await maybe

        return {"route": route}

    async def _node_memory_and_rag_enrich(self, state: dict[str, Any]) -> dict[str, Any]:
        """SHARED PLATFORM NODE: Unified SQLite memory (stable vs ephemeral) + multi-turn coref carry-over + 5-table RAG."""
        trace_id = state.get("traceId")
        thread_id = str(state.get("threadId") or "")
        user_request = state.get("userRequest", "")
        context = state.get("context") or {}
        route = state.get("route") or {}
        sub_agents = route.get("subAgents") or []
        user_id = str(state.get("userId") or ((context.get("memory") or {}).get("profile") or {}).get("syncId") or "default")[:64]

        with trace_span(
            "supervisor.memory_and_rag",
            {"route_id": route.get("id", ""), "user_id": user_id},
            trace_id=trace_id,
        ) as attrs:
            # 1. Unified SQLite memory sync (stable profile) + ephemeral session tag isolation
            profile = (context.get("memory") or {}).get("profile")
            if isinstance(profile, dict) and any(profile.get(k) for k in ("home", "work", "frequentPlaces")):
                self.rag.sync_profile_memory(profile, user_id=user_id)

            ephemeral_tags = self.rag.extract_ephemeral_tags(user_request)
            if ephemeral_tags and not self.rag.SOLO_OVERRIDE_RE.search(user_request):
                await self.rag.add_user_memory(
                    f"本轮临时出行场景：{'、'.join(ephemeral_tags)}",
                    user_id=user_id,
                    city="武汉市",
                    kind="trip_note",
                    scope="ephemeral",
                    thread_id=thread_id,
                    ttl_hours=3.0,
                )

            recalled_memories = await self.rag.recall_user_memories(
                user_request,
                user_id=user_id,
                thread_id=thread_id,
                current_query=user_request,
                top_k=5,
            )

            # 2. Deterministic mentioned Wuhan places extraction + multi-turn Checkpoint entity carry-over
            mentioned_places = self.rag.extract_mentioned_places(user_request, limit=6)
            carried_over_entities: list[str] = []
            prev_anchor: dict[str, Any] | None = None
            prev_zone: str | None = None

            if thread_id and self.checkpointer is not None:
                prev_cp = self.checkpointer.get_latest(thread_id)
                if prev_cp and isinstance(prev_cp.state, dict):
                    prev_state = prev_cp.state
                    prev_anchor = prev_state.get("lastAnchor")
                    prev_zone = prev_state.get("lastZone")
                    prev_places = prev_state.get("mentionedPlaces") or []
                    if not mentioned_places and prev_places and COREF_FOLLOWUP_RE.search(user_request):
                        mentioned_places = prev_places[:4]
                        carried_over_entities = [p["name"] for p in mentioned_places if p.get("name")]

            # Resolve pronoun-expanded query for RAG/corridor/isochrone when user says "它/那里/附近"
            effective_request = user_request
            anchor_name_fallback = (
                mentioned_places[0]["name"]
                if mentioned_places
                else ((prev_anchor or {}).get("name") if isinstance(prev_anchor, dict) else "")
            )
            if anchor_name_fallback and COREF_FOLLOWUP_RE.search(user_request):
                effective_request = re.sub(r"那它|那里|那儿|它|那附近|那边", anchor_name_fallback, user_request)

            # 3. Hybrid RAG knowledge search for Wuhan places/rules/dining/spatial/city queries
            rag_hits: list[dict[str, Any]] = []
            need_rag = (
                "city_intel_agent" in sub_agents
                or "map_agent" in sub_agents
                or bool(mentioned_places)
                or bool(SPATIAL_EXPLORE_RE.search(effective_request))
            )
            if need_rag:
                rag_hits = await self.rag.search(effective_request, city="武汉市", top_k=4)

            # 4. Domain-specific deterministic enrichers (making commute & map agents deeply intelligent!)
            commute_audit = None
            if "commute_agent" in sub_agents:
                commute_audit = audit_commute_constraints(
                    effective_request,
                    mentioned_places,
                    mode="driving" if re.search(r"驾车|开车|自驾", effective_request) else "auto",
                )

            spatial_explore = None
            route_corridor = None
            isochrone_reachable = None
            live_city_pulse = None

            def _infer_cat(text: str) -> str | None:
                if re.search(r"充电桩|充电站|充电", text):
                    return "charging"
                if re.search(r"停车场|停车位|停车", text):
                    return "parking"
                if re.search(r"美食|餐厅|好吃|菜|饭|宵夜", text):
                    return "food"
                if re.search(r"酒店|住宿|宾馆", text):
                    return "hotel"
                if re.search(r"景点|景区|好玩|逛|博物馆|公园", text):
                    return "attraction"
                return None

            def _infer_mode(text: str, default_mode: str = "driving") -> str:
                if re.search(r"步行|走路", text):
                    return "walking"
                if re.search(r"骑行|单车|自行车", text):
                    return "bicycling"
                if re.search(r"公交|地铁|轨道", text):
                    return "transit"
                if re.search(r"驾车|开车|自驾", text):
                    return "driving"
                return default_mode

            price_match = re.search(r"(?:人均|预算|不超过|以内|以下)\s*(\d{2,4})", effective_request)
            max_price = float(price_match.group(1)) if price_match else None
            res_free = bool(re.search(r"免预约|不用预约|无需预约", effective_request))

            # 4a. Route Corridor Buffer Search (real Amap road polyline + Haversine buffer)
            cor_match = CORRIDOR_QUERY_RE.search(effective_request)
            if cor_match:
                buf_match = re.search(r"(\d{3,4})\s*(?:米|m)", effective_request, re.IGNORECASE)
                buf_m = int(buf_match.group(1)) if buf_match else 800
                route_corridor = await route_corridor_search(
                    cor_match.group(1).strip(),
                    cor_match.group(2).strip(),
                    mode=_infer_mode(effective_request, "driving"),
                    category=_infer_cat(effective_request),
                    buffer_m=max(200, min(3000, buf_m)),
                    max_price=max_price,
                    reservation_free_only=res_free,
                    limit=6,
                    rag=self.rag,
                    trace_id=trace_id,
                )

            # 4b. Real-Road Isochrone Reachability Analysis
            iso_match = ISOCHRONE_QUERY_RE.search(effective_request)
            if iso_match and not route_corridor:
                anchor_text = re.sub(r"^(?:请问|帮我查|查一下|看看|从)", "", iso_match.group(1)).strip()
                if anchor_text in {"那", "那里", "那儿", "它", "这", "这里"} and anchor_name_fallback:
                    anchor_text = anchor_name_fallback
                max_mins = int(iso_match.group(2))
                iso_cat = _infer_cat(effective_request)
                if iso_cat in {"charging", "parking"}:
                    iso_cat = None
                isochrone_reachable = await isochrone_reachable_search(
                    anchor_text,
                    max_minutes=max_mins,
                    mode=_infer_mode(effective_request, "transit"),
                    category=iso_cat,
                    max_price=max_price,
                    reservation_free_only=res_free,
                    limit=6,
                    rag=self.rag,
                    trace_id=trace_id,
                )

            # 4c. Zone Spatial Exploration or Nearby Carry-Over Search
            if not route_corridor and not isochrone_reachable and (
                ("map_agent" in sub_agents and SPATIAL_EXPLORE_RE.search(effective_request))
                or (carried_over_entities and re.search(r"附近|周边|好吃|餐厅|美食|景点", user_request))
            ):
                cat = _infer_cat(effective_request)
                if cat in {"charging", "parking"}:
                    cat = None
                if mentioned_places and mentioned_places[0].get("gcj") and re.search(r"附近|周边", user_request):
                    lng, lat = mentioned_places[0]["gcj"]
                    near_items = self.rag.search_nearby_places(
                        lng, lat, category=cat or "food", radius_m=1500, max_price=max_price, limit=6
                    )
                    spatial_explore = {
                        "zone": mentioned_places[0].get("zone"),
                        "anchor": mentioned_places[0]["name"],
                        "count": len(near_items),
                        "places": near_items,
                        "corridors": self.rag.get_place_relations(mentioned_places[0]["id"])[:4],
                    }
                else:
                    spatial_explore = self.rag.explore_spatial_zone(
                        zone=prev_zone if (carried_over_entities and not mentioned_places) else None,
                        category=cat,
                        max_price=max_price,
                        reservation_free_only=res_free,
                        query=effective_request,
                        limit=6,
                    )

            # 4d. Live Dynamic City Pulse (real Amap TMC 5 corridors + live weather + Open-Meteo AQI/rain)
            if LIVE_PULSE_QUERY_RE.search(effective_request) or (
                "city_intel_agent" in sub_agents and re.search(r"路况|拥堵|天气|空气|AQI", effective_request)
            ):
                live_city_pulse = await fetch_live_city_pulse(trace_id=trace_id)

            # Persist anchor & zone for multi-turn continuity in next Checkpoint
            last_anchor = prev_anchor
            last_zone = prev_zone
            if isochrone_reachable and isochrone_reachable.get("ok"):
                last_anchor = isochrone_reachable.get("anchor")
            elif route_corridor and route_corridor.get("ok"):
                last_anchor = route_corridor.get("destination")
            elif mentioned_places:
                last_anchor = {"name": mentioned_places[0]["name"], "gcj": mentioned_places[0].get("gcj")}
                last_zone = mentioned_places[0].get("zone") or last_zone

            attrs["rag_hits"] = len(rag_hits)
            attrs["mentioned_places"] = len(mentioned_places)
            attrs["carried_over"] = len(carried_over_entities)
            attrs["memories"] = len(recalled_memories)
            attrs["ephemeral_tags"] = ",".join(ephemeral_tags)
            attrs["has_commute_audit"] = bool(commute_audit)
            attrs["has_spatial_explore"] = bool(spatial_explore)
            attrs["has_route_corridor"] = bool(route_corridor and route_corridor.get("ok"))
            attrs["has_isochrone"] = bool(isochrone_reachable and isochrone_reachable.get("ok"))
            attrs["has_live_pulse"] = bool(live_city_pulse and live_city_pulse.get("realtime"))

        return {
            "userId": user_id,
            "recalledMemories": recalled_memories,
            "ephemeralTags": ephemeral_tags,
            "mentionedPlaces": mentioned_places,
            "carriedOverEntities": carried_over_entities,
            "lastAnchor": last_anchor,
            "lastZone": last_zone,
            "ragHits": rag_hits,
            "commuteAudit": commute_audit,
            "spatialExplore": spatial_explore,
            "routeCorridor": route_corridor,
            "isochroneReachable": isochrone_reachable,
            "liveCityPulse": live_city_pulse,
        }

    def _build_specialist_messages(self, state: dict[str, Any]) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, Any]]:
        route = state.get("route") or {}
        context = state.get("context") or {}
        tool_results = state.get("toolResults") or []
        final_synthesis = bool(state.get("finalSynthesis"))
        thread_id = str(state.get("threadId") or "default")

        # Compact grounded platform bundle injected into EVERY specialist
        platform_bundle: dict[str, Any] = {
            "unifiedMemory": [m["content"] for m in (state.get("recalledMemories") or [])[:5]],
            "mentionedPlaces": [
                {
                    "name": p["name"],
                    "category": p["category"],
                    "zone": p["zoneLabel"],
                    "gcj": p["gcj"],
                    "ticketPrice": p["ticketPrice"],
                    "closedWeekdays": p["closedWeekdays"],
                    "reservationPolicy": p["reservationPolicy"],
                    "openHours": p["openHours"],
                    "signatureItems": p["signatureItems"],
                    "sourceTier": p["sourceTier"],
                }
                for p in (state.get("mentionedPlaces") or [])[:5]
            ],
            "ragKnowledge": [
                {
                    "title": h.get("title"),
                    "zone": h.get("zone"),
                    "sourceTier": h.get("sourceTier"),
                    "snippet": _clamp_text(h.get("text") or "", 260),
                }
                for h in (state.get("ragHits") or [])[:4]
            ],
        }
        if state.get("commuteAudit"):
            platform_bundle["commuteAudit"] = state["commuteAudit"]
        if state.get("spatialExplore"):
            se = state["spatialExplore"]
            platform_bundle["spatialExplore"] = {
                "zone": se.get("zone"),
                "count": se.get("count"),
                "places": [
                    {
                        "name": p["name"],
                        "category": p["category"],
                        "zoneLabel": p["zoneLabel"],
                        "gcj": p["gcj"],
                        "price": p.get("price"),
                        "reservationPolicy": p.get("reservationPolicy"),
                        "summary": _clamp_text(p.get("summary") or "", 100),
                    }
                    for p in (se.get("places") or [])[:6]
                ],
                "corridors": [
                    f"{c['srcName']} <-> {c['dstName']} ({c['type']}: {c.get('note', '')})"
                    for c in (se.get("corridors") or [])[:4]
                ],
            }
        if state.get("routeCorridor") and state["routeCorridor"].get("ok"):
            rc = state["routeCorridor"]
            platform_bundle["routeCorridor"] = {
                "origin": rc["origin"]["name"],
                "destination": rc["destination"]["name"],
                "mode": rc["mode"],
                "bufferM": rc["bufferM"],
                "routeDistanceM": rc["routeDistanceM"],
                "routeDurationMins": rc["routeDurationMins"],
                "routeSource": rc["routeSource"],
                "places": rc["places"][:6],
            }
        if state.get("isochroneReachable") and state["isochroneReachable"].get("ok"):
            iso = state["isochroneReachable"]
            platform_bundle["isochroneReachable"] = {
                "anchor": iso["anchor"]["name"],
                "mode": iso["mode"],
                "maxMinutes": iso["maxMinutes"],
                "routingSource": iso["routingSource"],
                "places": iso["places"][:6],
            }
        if state.get("liveCityPulse"):
            lp = state["liveCityPulse"]
            platform_bundle["liveCityPulse"] = {
                "fetchedAt": lp.get("fetchedAt"),
                "realtime": lp.get("realtime"),
                "traffic": {
                    "source": (lp.get("traffic") or {}).get("source"),
                    "cityAvgCongestionIndex": (lp.get("traffic") or {}).get("cityAvgCongestionIndex"),
                    "cityAvgSpeedKmh": (lp.get("traffic") or {}).get("cityAvgSpeedKmh"),
                    "corridors": [
                        {
                            "name": c.get("name"),
                            "level": c.get("level"),
                            "liveSpeedKmh": c.get("liveSpeedKmh"),
                            "liveDurationMins": c.get("liveDurationMins"),
                            "congestionIndex": c.get("congestionIndex"),
                        }
                        for c in ((lp.get("traffic") or {}).get("corridors") or [])
                    ],
                },
                "weather": lp.get("weather"),
                "airQuality": lp.get("airQuality"),
                "restriction": lp.get("restriction"),
            }

        # Trim redundant context fields already represented in `platform_bundle` / `tool_results` to keep prefill fast
        compact_ctx = {k: v for k, v in context.items() if k not in ("connectors",)}
        if isinstance(compact_ctx.get("memory"), dict):
            mem = compact_ctx["memory"]
            compact_ctx["memory"] = {
                "profile": mem.get("profile") or {},
                "recentActions": (mem.get("recentActions") or [])[-3:],
            }
        if tool_results and "trip" in compact_ctx:
            compact_ctx.pop("trip", None)

        bj_str = _bj_now().strftime("%Y-%m-%d %H:%M:%S (周" + "一二三四五六日"[_bj_now().weekday()] + ")")
        offloaded_tools, offload_stats = offload_tool_results(tool_results, thread_id=thread_id)
        volatile_ctx: dict[str, Any] = {
            "platformKnowledge": platform_bundle,
            "pageState": compact_ctx,
        }
        pinned = state.get("pinnedConstraints") or {}
        if pinned:
            volatile_ctx["pinnedNumericConstraints"] = pinned

        continuation_inst = (FINAL_SYNTHESIS_PROMPT if final_synthesis else CONTINUATION_PROMPT) if tool_results else ""
        system_messages, chat_messages, kv_meta = build_kv_cache_friendly_messages(
            static_system_prompt=route.get("systemPrompt", ""),
            history_messages=state.get("messages") or [],
            volatile_context=volatile_ctx,
            bj_time_str=bj_str,
            continuation_instruction=continuation_inst,
            offloaded_tool_results=offloaded_tools or None,
        )
        ctx_eng_meta = {
            **kv_meta,
            "offloadStats": offload_stats,
            "pinnedConstraints": pinned,
        }
        return system_messages, chat_messages, ctx_eng_meta

    async def _node_specialist(self, state: dict[str, Any]) -> dict[str, Any]:
        trace_id = state.get("traceId")
        route = state.get("route") or {}
        final_synthesis = bool(state.get("finalSynthesis"))
        stream_mode = bool(state.get("_stream"))
        on_delta = state.get("_on_delta")
        system_messages, chat_messages, ctx_eng_meta = self._build_specialist_messages(state)
        tools = route.get("tools") or []
        sandbox_runs: list[dict[str, Any]] = []

        span_name = f"supervisor.specialist.{route.get('id', 'default')}"
        with trace_span(
            span_name,
            {
                "final_synthesis": final_synthesis,
                "tool_count": len(tools),
                "static_prefix_hash": ctx_eng_meta["staticPrefixHash"],
                "cacheable_prefix_ratio": ctx_eng_meta["cacheablePrefixRatio"],
                "offloaded_tools": ctx_eng_meta["offloadStats"]["offloadedCount"],
            },
            trace_id=trace_id,
        ) as attrs:
            if stream_mode:
                result = await self._call_qwen_stream(
                    system_messages=system_messages,
                    messages=chat_messages,
                    tools=tools,
                    final_synthesis=final_synthesis,
                    on_delta=on_delta,
                )
            else:
                result = await self._call_qwen_once(
                    system_messages=system_messages,
                    messages=chat_messages,
                    tools=tools,
                    final_synthesis=final_synthesis,
                )
            attrs["ok"] = bool(result.get("ok"))
            usage = result.get("usage") or {}
            if isinstance(usage, dict):
                attrs["prompt_tokens"] = int(usage.get("prompt_tokens") or 0)
                attrs["completion_tokens"] = int(usage.get("completion_tokens") or 0)
                attrs["model"] = self._api_config()[2]

        if not result.get("ok"):
            return {"error": result.get("error") or "智能体推理失败", "llmOk": False}

        itinerary = (state.get("context") or {}).get("itinerary")
        parsed = parse_llm_tool_response(result.get("message") or {}, itinerary=itinerary, allow_actions=not final_synthesis)

        # Server-side deterministic execution for `python_calc_sandbox` & `read_artifact`
        server_side_tools = [a for a in (parsed.get("actions") or []) if a.get("type") in {"python_calc_sandbox", "read_artifact"}]
        if server_side_tools and not final_synthesis:
            art_store = get_artifact_store()
            local_outputs: list[dict[str, Any]] = []
            for act in server_side_tools[:3]:
                if act["type"] == "python_calc_sandbox":
                    out = run_python_calc_sandbox(act["args"].get("code", ""))
                    sandbox_runs.append({"code": act["args"].get("code", "")[:240], **out})
                    local_outputs.append({"tool": "python_calc_sandbox", "output": out})
                elif act["type"] == "read_artifact":
                    out = art_store.read_section(
                        act["args"].get("artifact_id", ""),
                        section=act["args"].get("section", ""),
                        query=act["args"].get("query", ""),
                    )
                    local_outputs.append({"tool": "read_artifact", "output": out})
            follow_chat = [
                *chat_messages,
                {
                    "role": "user",
                    "content": f"[服务端安全沙箱/Artifact 确定性执行结果]\n{json.dumps(local_outputs, ensure_ascii=False)}\n请直接基于上述精确结果给出简洁中文回复。",
                },
            ]
            second = await self._call_qwen_once(
                system_messages=system_messages,
                messages=follow_chat,
                tools=[],
                final_synthesis=True,
            )
            if second.get("ok"):
                second_parsed = parse_llm_tool_response(second.get("message") or {}, itinerary=itinerary, allow_actions=False)
                remaining_actions = [a for a in (parsed.get("actions") or []) if a.get("type") not in {"python_calc_sandbox", "read_artifact"}]
                parsed = {
                    "content": second_parsed.get("content") or parsed.get("content") or "",
                    "actions": remaining_actions,
                }
                result["usage"] = second.get("usage") or result.get("usage")

        return {
            "llmOk": True,
            "agentResponse": parsed,
            "usage": result.get("usage"),
            "contextEngineering": {**ctx_eng_meta, "sandboxRuns": sandbox_runs},
            "_tokens_used": int((result.get("usage") or {}).get("total_tokens") or 0),
            "_system_messages": system_messages,
            "_chat_messages": chat_messages,
        }

    async def _node_response_critic(self, state: dict[str, Any]) -> dict[str, Any]:
        """SHARED CRITIC & REFLEXION NODE across ALL 4 agents."""
        if not state.get("llmOk"):
            return {}
        trace_id = state.get("traceId")
        route = state.get("route") or {}
        tools = route.get("tools") or []
        final_synthesis = bool(state.get("finalSynthesis"))
        tool_results = state.get("toolResults") or []
        use_tools = (not final_synthesis) and bool(tools)
        agent_resp = dict(state.get("agentResponse") or {})
        usage = state.get("usage")
        retried = False
        auto_appended_warning = False

        with trace_span("supervisor.critic_guardrail", {"route_id": route.get("id", "")}, trace_id=trace_id) as attrs:
            # 1. Empty-promise Reflexion retry with tool_choice="required"
            if is_empty_promise(agent_resp, has_tools=use_tools, has_tool_results=bool(tool_results)):
                retried = True
                second = await self._call_qwen_once(
                    system_messages=state.get("_system_messages") or [],
                    messages=state.get("_chat_messages") or [],
                    tools=tools,
                    final_synthesis=False,
                    tool_choice="required",
                )
                if second.get("ok"):
                    itinerary = (state.get("context") or {}).get("itinerary")
                    retry_resp = parse_llm_tool_response(second.get("message") or {}, itinerary=itinerary, allow_actions=True)
                    if retry_resp.get("actions"):
                        agent_resp = retry_resp
                        usage = second.get("usage") or usage

            # 2. Universal Grounding & Constraint Audit across ALL 4 specialists
            grounding = evaluate_chat_grounding(
                agent_resp.get("content") or "",
                sub_agents=route.get("subAgents") or [],
                rag_hits=state.get("ragHits"),
                mentioned_places=state.get("mentionedPlaces"),
                tool_results=tool_results,
                commute_audit=state.get("commuteAudit"),
                actions=agent_resp.get("actions"),
            )

            # 3. Deterministic Safety Net: if a blocking closed-day warning was missed in final answer, append it
            commute_audit = state.get("commuteAudit")
            if commute_audit and commute_audit.get("blockingCount", 0) > 0 and not agent_resp.get("actions"):
                blocking_msgs = [
                    w["message"]
                    for w in commute_audit.get("warnings", [])
                    if w["severity"] == "blocking" and w.get("place") and "闭馆" not in (agent_resp.get("content") or "")
                ]
                if blocking_msgs:
                    auto_appended_warning = True
                    agent_resp["content"] = (agent_resp.get("content") or "") + "\n\n【出行安全核验提醒】" + " ".join(blocking_msgs)
                    grounding = evaluate_chat_grounding(
                        agent_resp["content"],
                        sub_agents=route.get("subAgents") or [],
                        rag_hits=state.get("ragHits"),
                        mentioned_places=state.get("mentionedPlaces"),
                        tool_results=tool_results,
                        commute_audit=commute_audit,
                        actions=agent_resp.get("actions"),
                    )

            # 4. Deterministic geometry enrichment: attach real Amap corridor polyline / isochrone polygon
            #    onto `highlight_places` so Mapbox 3D renders exact verified road geometry (zero LLM coordinate hallucination)
            rc = state.get("routeCorridor")
            iso = state.get("isochroneReachable")
            for action in agent_resp.get("actions") or []:
                if action.get("type") == "highlight_places":
                    if rc and rc.get("ok") and rc.get("corridorCoords"):
                        action["args"]["corridorCoords"] = rc["corridorCoords"]
                    if iso and iso.get("ok") and iso.get("isochronePolygon"):
                        action["args"]["isochronePolygon"] = iso["isochronePolygon"]
                        action["args"]["anchor"] = iso.get("anchor")

            # 5. If agent emitted update_memory, persist directly into unified SQLite memory too
            user_id = state.get("userId") or "default"
            for action in agent_resp.get("actions") or []:
                if action.get("type") == "update_memory":
                    args = action.get("args") or {}
                    profile_patch = {
                        "home": args.get("home"),
                        "work": args.get("work"),
                        "preferredMode": args.get("preferredMode"),
                        "frequentPlaces": (
                            [{"name": args["placeName"], "address": args["placeAddress"]}]
                            if args.get("placeName") and args.get("placeAddress")
                            else []
                        ),
                    }
                    self.rag.sync_profile_memory(profile_patch, user_id=user_id)

            attrs["retried"] = retried
            attrs["grounding_score"] = grounding["groundingScore"]
            attrs["auto_appended_warning"] = auto_appended_warning
            attrs["action_count"] = len(agent_resp.get("actions") or [])

        return {
            "agentResponse": agent_resp,
            "usage": usage,
            "retried": retried,
            "grounding": grounding,
            "autoAppendedWarning": auto_appended_warning,
        }

    async def run_turn(
        self,
        body: dict[str, Any],
        *,
        stream: bool = False,
        on_route: Callable[[dict[str, Any]], Any] | None = None,
        on_delta: Callable[[str], Any] | None = None,
        on_node: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        raw_messages = body.get("messages")
        if not isinstance(raw_messages, list):
            return {"status": 400, "error": "请输入问题"}
        messages = compact_history(raw_messages)
        if not messages:
            return {"status": 400, "error": "请输入问题"}

        # Extract pinned numeric constraints from older turns evicted during compaction
        pinned_constraints = extract_pinned_constraints(raw_messages[:-HISTORY_MAX_MESSAGES]) if len(raw_messages) > HISTORY_MAX_MESSAGES else {}

        user_request = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        context = _sanitise_context(body.get("context"))
        tool_results = [tr for tr in (body.get("toolResults") or [])[-10:] if isinstance(tr, dict)]
        final_synthesis = bool(body.get("finalSynthesis"))
        thread_id = str(body.get("threadId") or ((context.get("memory") or {}).get("profile") or {}).get("syncId") or f"chat-{uuid.uuid4().hex[:10]}")[:64]
        trace_id = uuid.uuid4().hex
        started = time.monotonic()

        initial_state: dict[str, Any] = {
            "traceId": trace_id,
            "threadId": thread_id,
            "userRequest": user_request,
            "messages": messages,
            "pinnedConstraints": pinned_constraints,
            "context": context,
            "toolResults": tool_results,
            "finalSynthesis": final_synthesis,
            "_stream": stream,
            "_on_route": on_route,
            "_on_delta": on_delta,
        }

        run_result = await self.graph.ainvoke(
            initial_state,
            thread_id=thread_id,
            respect_interrupts=False,
            metadata={"runtime": "unified_supervisor", "userRequest": user_request[:120]},
            on_event=on_node,
        )
        final_state = run_result.state
        if not final_state.get("llmOk"):
            return {"status": 502, "error": final_state.get("error") or "智能体服务暂不可用"}

        _, _, model, _ = self._api_config()
        route = final_state.get("route") or {}
        agent_resp = final_state.get("agentResponse") or {}
        grounding = final_state.get("grounding") or {}
        latency_ms = round((time.monotonic() - started) * 1000)

        return {
            "status": 200,
            "payload": {
                **agent_resp,
                "agent": {
                    "id": route.get("id"),
                    "label": route.get("label"),
                    "subAgents": route.get("subAgents") or [],
                    "routeSource": route.get("routeSource"),
                    "toolCount": len(route.get("tools") or []),
                    "mode": agent_resp.get("mode"),
                    "retried": bool(final_state.get("retried")),
                    "runtime": "python_supervisor_stategraph",
                },
                "grounding": grounding,
                "commuteAudit": final_state.get("commuteAudit"),
                "spatialExplore": (
                    {
                        "zone": final_state["spatialExplore"].get("zone"),
                        "count": final_state["spatialExplore"].get("count"),
                        "corridorCount": len(final_state["spatialExplore"].get("corridors") or []),
                    }
                    if final_state.get("spatialExplore")
                    else None
                ),
                "routeCorridor": (
                    {
                        "origin": final_state["routeCorridor"]["origin"]["name"],
                        "destination": final_state["routeCorridor"]["destination"]["name"],
                        "bufferM": final_state["routeCorridor"]["bufferM"],
                        "routeSource": final_state["routeCorridor"]["routeSource"],
                        "count": final_state["routeCorridor"]["count"],
                    }
                    if final_state.get("routeCorridor") and final_state["routeCorridor"].get("ok")
                    else None
                ),
                "isochroneReachable": (
                    {
                        "anchor": final_state["isochroneReachable"]["anchor"]["name"],
                        "mode": final_state["isochroneReachable"]["mode"],
                        "maxMinutes": final_state["isochroneReachable"]["maxMinutes"],
                        "routingSource": final_state["isochroneReachable"]["routingSource"],
                        "count": final_state["isochroneReachable"]["count"],
                    }
                    if final_state.get("isochroneReachable") and final_state["isochroneReachable"].get("ok")
                    else None
                ),
                "liveCityPulse": final_state.get("liveCityPulse"),
                "carriedOverEntities": final_state.get("carriedOverEntities") or [],
                "ephemeralTags": final_state.get("ephemeralTags") or [],
                "contextEngineering": final_state.get("contextEngineering"),
                "graph": {
                    "threadId": run_result.thread_id,
                    "checkpointId": run_result.checkpoint_id,
                    "traceId": trace_id,
                    "visitedNodes": run_result.visited_nodes,
                    "status": run_result.status,
                    "haltReason": run_result.halt_reason,
                },
                "model": model,
                "latencyMs": latency_ms,
                **({"usage": final_state["usage"]} if final_state.get("usage") else {}),
            },
        }


_supervisor_instance: UnifiedCitySupervisor | None = None


def get_supervisor() -> UnifiedCitySupervisor:
    global _supervisor_instance
    if _supervisor_instance is None:
        _supervisor_instance = UnifiedCitySupervisor()
    return _supervisor_instance


def set_supervisor(instance: UnifiedCitySupervisor | None) -> None:
    global _supervisor_instance
    _supervisor_instance = instance


async def stream_supervisor_sse(body: dict[str, Any], supervisor: UnifiedCitySupervisor | None = None) -> AsyncIterator[str]:
    """Async SSE generator compatible with `QwenAssistant.vue` (`route` / `graph_node` / `delta` / `done` / `error`)."""
    sup = supervisor or get_supervisor()
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def _on_route(route: dict[str, Any]) -> None:
        await queue.put((
            "route",
            {
                "id": route.get("id"),
                "label": route.get("label"),
                "subAgents": route.get("subAgents") or [],
                "routeSource": route.get("routeSource"),
                "toolCount": len(route.get("tools") or []),
                "runtime": "python_supervisor_stategraph",
            },
        ))

    async def _on_delta(text: str) -> None:
        await queue.put(("delta", {"text": text}))

    async def _on_node(event: dict[str, Any]) -> None:
        if event.get("type") in {"node_start", "node_end"}:
            await queue.put(("graph_node", {"phase": event["type"], "node": event.get("node")}))

    async def _runner() -> None:
        try:
            result = await sup.run_turn(body, stream=True, on_route=_on_route, on_delta=_on_delta, on_node=_on_node)
            if result.get("status") != 200:
                await queue.put(("error", {"error": result.get("error") or "智能体流式响应失败"}))
            else:
                await queue.put(("done", result["payload"]))
        except Exception as exc:
            await queue.put(("error", {"error": str(exc) or "智能体执行异常"}))
        finally:
            await queue.put(None)

    task = asyncio.create_task(_runner())
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            event_name, payload = item
            yield f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    finally:
        if not task.done():
            task.cancel()
