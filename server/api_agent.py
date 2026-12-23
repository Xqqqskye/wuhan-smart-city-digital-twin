"""Unified Supervisor StateGraph HTTP API (`/api/agent/*`, `/api/qwen*`): chat, traces, memory, spatial tools."""

from __future__ import annotations

import os
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi import Request as FastAPIRequest
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from server.context_engineering import get_artifact_store
from server.critic import audit_commute_constraints
from server.http_client import get_http_client
from server.rag import get_rag_engine
from server.sandbox import run_python_calc_sandbox
from server.spatial import fetch_live_city_pulse, isochrone_reachable_search, route_corridor_search
from server.supervisor_graph import (
    SUB_AGENTS as SUPERVISOR_SUB_AGENTS,
    TOOL_GOVERNANCE,
    TOOL_SCHEMAS,
    get_supervisor,
    get_supervisor_checkpointer,
    stream_supervisor_sse,
)
from server.telemetry import get_trace_tree, recent_traces

router = APIRouter()


# ---------------------------------------------------------------------------
# Unified Single-Runtime Python Supervisor StateGraph Endpoints (Option B)
# ---------------------------------------------------------------------------


class SpatialExploreRequest(BaseModel):
    zone: str | None = Field(default=None, max_length=40)
    category: Literal["attraction", "food", "hotel"] | None = None
    maxPrice: float | None = Field(default=None, ge=0, le=50000)
    reservationFreeOnly: bool = False
    query: str = Field(default="", max_length=160)
    city: str = Field(default="武汉市", max_length=40)
    limit: int = Field(default=8, ge=1, le=20)


class CommuteAuditRequest(BaseModel):
    query: str = Field(default="", max_length=240)
    mode: Literal["auto", "driving", "transit", "walking", "bicycling"] = "auto"
    city: str = Field(default="武汉市", max_length=40)


class UnifiedMemorySyncRequest(BaseModel):
    userId: str = Field(default="default", max_length=64)
    city: str = Field(default="武汉市", max_length=40)
    profile: dict[str, Any] = Field(default_factory=dict)


async def _read_json_object(request: FastAPIRequest) -> dict:
    """Parse the request body and require a JSON object (a bare list/string would crash `.get` downstream)."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求格式无效")
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须是 JSON 对象")
    return body


@router.get("/api/agent/status")
@router.get("/api/qwen/status")
async def unified_agent_status():
    api_key = (os.getenv("DASHSCOPE_API_KEY") or os.getenv("QWEN_API_KEY") or "").strip()
    model = (os.getenv("QWEN_MODEL") or "qwen-plus").strip()
    router_model = (os.getenv("QWEN_ROUTER_MODEL") or model).strip()
    search_model = (os.getenv("QWEN_SEARCH_MODEL") or "qwen-plus").strip()
    city_search_enabled = os.getenv("QWEN_CITY_SEARCH_ENABLED", "true").lower() != "false"
    return {
        "configured": bool(api_key),
        "runtime": "python_supervisor_stategraph",
        "model": model,
        "routerModel": router_model,
        "citySearchEnabled": bool(api_key and city_search_enabled),
        "searchModel": search_model,
        "streaming": True,
        "specialists": [
            {"id": aid, "label": spec["label"], "toolCount": len(spec["tools"])}
            for aid, spec in SUPERVISOR_SUB_AGENTS.items()
        ],
        "rag": get_rag_engine().status(),
    }


@router.post("/api/agent/chat")
@router.post("/api/qwen")
async def unified_agent_chat(request: FastAPIRequest):
    body = await _read_json_object(request)
    result = await get_supervisor().run_turn(body, stream=False)
    if result.get("status") != 200:
        return JSONResponse(status_code=result.get("status", 502), content={"error": result.get("error", "助手暂不可用")})
    return result["payload"]


@router.post("/api/agent/chat/stream")
@router.post("/api/qwen/stream")
async def unified_agent_chat_stream(request: FastAPIRequest):
    body = await _read_json_object(request)
    return StreamingResponse(
        stream_supervisor_sse(body, get_supervisor()),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get("/api/agent/traces")
async def unified_agent_traces(limit: int = Query(default=60, ge=1, le=200), prefix: str | None = Query(default=None)):
    return recent_traces(limit=limit, name_prefix=prefix)


@router.get("/api/agent/traces/report")
async def unified_agent_traces_report(limit: int = Query(default=300, ge=1, le=1000)):
    from server.telemetry import trace_report
    return trace_report(limit=limit)


@router.get("/api/agent/traces/{trace_id}")
async def unified_agent_trace_tree(trace_id: str):
    tree = get_trace_tree(trace_id)
    if not tree:
        raise HTTPException(404, "未找到该 Trace 执行树")
    return tree


class SandboxCalcRequest(BaseModel):
    code: str = Field(min_length=1, max_length=3000)
    variables: dict[str, Any] = Field(default_factory=dict)


@router.post("/api/agent/sandbox/calc")
async def unified_agent_sandbox_calc(body: SandboxCalcRequest):
    return run_python_calc_sandbox(body.code, variables=body.variables)


@router.get("/api/agent/artifacts/{artifact_id}")
async def unified_agent_artifact_read(
    artifact_id: str,
    section: str = Query(default="", max_length=100),
    query: str = Query(default="", max_length=80),
):
    res = get_artifact_store().read_section(artifact_id, section=section, query=query)
    if not res.get("ok"):
        raise HTTPException(404, res.get("error") or "未找到 Artifact")
    return res


@router.get("/api/agent/governance")
async def unified_agent_governance():
    return {
        "totalTools": len(TOOL_SCHEMAS),
        "governedTools": len(TOOL_GOVERNANCE),
        "tools": TOOL_GOVERNANCE,
        "artifactStore": get_artifact_store().stats(),
    }


@router.get("/api/agent/threads")
async def unified_agent_threads(limit: int = Query(default=20, ge=1, le=50)):
    records = get_supervisor_checkpointer().list_threads(limit=limit)
    return {"threads": [r.summary() for r in records]}


@router.get("/api/agent/threads/{thread_id}/history")
async def unified_agent_thread_history(thread_id: str, limit: int = Query(default=20, ge=1, le=50)):
    records = get_supervisor_checkpointer().list_history(thread_id, limit=limit)
    if not records:
        raise HTTPException(404, "未找到该会话检查点")
    return {"threadId": thread_id, "checkpoints": [r.summary() for r in records]}


@router.post("/api/agent/memory/sync")
async def unified_memory_sync(body: UnifiedMemorySyncRequest):
    saved = get_rag_engine().sync_profile_memory(body.profile, user_id=body.userId, city=body.city)
    return {"ok": True, "userId": body.userId, "syncedCount": len(saved), "items": saved}


@router.get("/api/agent/memory")
async def unified_memory_get(
    query: str = Query(default="", max_length=200),
    userId: str = Query(default="default", max_length=64),
    city: str = Query(default="武汉市", max_length=40),
    topK: int = Query(default=8, ge=1, le=20),
):
    items = await get_rag_engine().recall_user_memories(query, user_id=userId, city=city, top_k=topK)
    return {"userId": userId, "city": city, "memories": items}


@router.post("/api/agent/spatial/explore")
async def unified_spatial_explore(body: SpatialExploreRequest):
    return get_rag_engine().explore_spatial_zone(
        zone=body.zone,
        category=body.category,
        max_price=body.maxPrice,
        reservation_free_only=body.reservationFreeOnly,
        query=body.query,
        city=body.city,
        limit=body.limit,
    )


@router.post("/api/agent/commute/audit")
async def unified_commute_audit(body: CommuteAuditRequest):
    mentioned = get_rag_engine().extract_mentioned_places(body.query, city=body.city, limit=6)
    audit = audit_commute_constraints(body.query, mentioned, mode=body.mode)
    return {"query": body.query, "mentionedPlaces": mentioned, "audit": audit}


class RouteCorridorRequest(BaseModel):
    origin: str = Field(min_length=1, max_length=80)
    destination: str = Field(min_length=1, max_length=80)
    mode: Literal["driving", "transit", "walking", "bicycling"] = "driving"
    category: Literal["attraction", "food", "hotel", "charging", "parking"] | None = None
    bufferM: int = Field(default=800, ge=150, le=3000)
    maxPrice: float | None = Field(default=None, ge=0, le=50000)
    reservationFreeOnly: bool = False
    limit: int = Field(default=8, ge=1, le=20)


class IsochroneRequest(BaseModel):
    anchor: str = Field(min_length=1, max_length=80)
    maxMinutes: int = Field(default=30, ge=5, le=90)
    mode: Literal["transit", "driving", "walking", "bicycling"] = "transit"
    category: Literal["attraction", "food", "hotel"] | None = None
    maxPrice: float | None = Field(default=None, ge=0, le=50000)
    reservationFreeOnly: bool = False
    limit: int = Field(default=8, ge=1, le=20)


@router.post("/api/agent/spatial/corridor")
async def unified_spatial_corridor(body: RouteCorridorRequest):
    async with get_http_client() as client:
        return await route_corridor_search(
            body.origin,
            body.destination,
            mode=body.mode,
            category=body.category,
            buffer_m=body.bufferM,
            max_price=body.maxPrice,
            reservation_free_only=body.reservationFreeOnly,
            limit=body.limit,
            rag=get_rag_engine(),
            client=client,
        )


@router.post("/api/agent/spatial/isochrone")
async def unified_spatial_isochrone(body: IsochroneRequest):
    async with get_http_client() as client:
        return await isochrone_reachable_search(
            body.anchor,
            max_minutes=body.maxMinutes,
            mode=body.mode,
            category=body.category,
            max_price=body.maxPrice,
            reservation_free_only=body.reservationFreeOnly,
            limit=body.limit,
            rag=get_rag_engine(),
            client=client,
        )


@router.get("/api/agent/city/pulse")
async def unified_city_pulse(refresh: bool = Query(default=False)):
    async with get_http_client() as client:
        return await fetch_live_city_pulse(force_refresh=refresh, client=client)
