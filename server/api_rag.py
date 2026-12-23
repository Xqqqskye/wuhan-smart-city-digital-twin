"""Hybrid-RAG knowledge/memory HTTP API (`/api/travel/rag/*`, `/api/travel/traces`)."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from server.http_client import get_http_client
from server.rag import get_rag_engine
from server.telemetry import recent_traces

router = APIRouter()


class RagSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=240)
    city: str = Field(default="武汉市", max_length=40)
    domain: str | None = Field(default=None, max_length=30)
    category: str | None = Field(default=None, max_length=30)
    zone: str | None = Field(default=None, max_length=40)
    targetDate: str | None = Field(default=None, max_length=20)
    userId: str = Field(default="default", max_length=64)
    topK: int = Field(default=5, ge=1, le=20)


class RagIngestRequest(BaseModel):
    places: list[dict] = Field(default_factory=list, max_length=100)
    relations: list[dict] = Field(default_factory=list, max_length=200)
    chunks: list[dict] = Field(default_factory=list, max_length=100)
    records: list[dict] = Field(default_factory=list, max_length=100)


class RagMemoryRequest(BaseModel):
    content: str = Field(min_length=1, max_length=300)
    kind: Literal["preference", "avoid", "trip_note"] = "preference"
    city: str = Field(default="武汉市", max_length=40)
    userId: str = Field(default="default", max_length=64)


class RagFeedbackRequest(BaseModel):
    poiName: str = Field(min_length=1, max_length=120)
    action: Literal["delete_stop", "edit_price", "replace_stop", "keep_stop"] = "delete_stop"
    poiId: str = Field(default="", max_length=80)
    city: str = Field(default="武汉市", max_length=40)
    userId: str = Field(default="default", max_length=64)
    payload: dict = Field(default_factory=dict)


@router.get("/api/travel/rag/status")
async def rag_status():
    return get_rag_engine().status()


@router.post("/api/travel/rag/search")
async def rag_search(body: RagSearchRequest):
    rag = get_rag_engine()
    async with get_http_client() as client:
        hits, memories = await asyncio.gather(
            rag.search(
                body.query, body.city,
                domain=body.domain or body.category,
                zone=body.zone,
                target_date=body.targetDate,
                top_k=body.topK,
                client=client,
            ),
            rag.recall_user_memories(body.query, user_id=body.userId, city=body.city, top_k=3, client=client),
        )
    return {
        "query": body.query,
        "city": body.city,
        "mode": hits[0]["mode"] if hits else "empty",
        "results": hits,
        "userMemories": memories,
    }


@router.post("/api/travel/rag/ingest")
async def rag_ingest(body: RagIngestRequest):
    merged_chunks = [*body.chunks, *body.records]
    if not (body.places or body.relations or merged_chunks):
        raise HTTPException(422, "请至少提供 places、relations 或 chunks 中的一项。")
    async with get_http_client() as client:
        stats = await get_rag_engine().ingest_bundle(
            places=body.places, relations=body.relations, chunks=merged_chunks, client=client
        )
    return {"ok": True, **stats, "status": get_rag_engine().status()}


@router.post("/api/travel/rag/memory")
async def rag_add_memory(body: RagMemoryRequest):
    async with get_http_client() as client:
        item = await get_rag_engine().add_user_memory(
            body.content, user_id=body.userId, city=body.city, kind=body.kind, client=client
        )
    return {"ok": True, "memory": item}


@router.get("/api/travel/rag/memory")
async def rag_get_memory(
    query: str = Query(default="", max_length=200),
    city: str = Query(default="武汉市", max_length=40),
    userId: str = Query(default="default", max_length=64),
    topK: int = Query(default=5, ge=1, le=20),
):
    async with get_http_client() as client:
        items = await get_rag_engine().recall_user_memories(query, user_id=userId, city=city, top_k=topK, client=client)
    return {"userId": userId, "city": city, "memories": items}


class RagNearbyRequest(BaseModel):
    lng: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)
    city: str = Field(default="武汉市", max_length=40)
    category: Literal["attraction", "food", "hotel"] = "food"
    radiusM: int = Field(default=2000, ge=100, le=20000)
    zone: str | None = Field(default=None, max_length=40)
    query: str = Field(default="", max_length=100)
    limit: int = Field(default=8, ge=1, le=30)


@router.post("/api/travel/rag/nearby")
async def rag_nearby(body: RagNearbyRequest):
    items = get_rag_engine().search_nearby_places(
        body.lng, body.lat,
        city=body.city, category=body.category, radius_m=body.radiusM,
        zone=body.zone, query=body.query, limit=body.limit,
    )
    return {"city": body.city, "category": body.category, "count": len(items), "results": items}


@router.get("/api/travel/traces")
async def travel_traces(limit: int = Query(default=40, ge=1, le=200), prefix: str | None = Query(default=None)):
    return recent_traces(limit=limit, name_prefix=prefix)


@router.post("/api/travel/rag/feedback")
async def rag_feedback(body: RagFeedbackRequest):
    rec = get_rag_engine().record_feedback(
        body.poiName, body.action, poi_id=body.poiId, city=body.city, user_id=body.userId, payload=body.payload
    )
    return {"ok": True, "feedback": rec}
