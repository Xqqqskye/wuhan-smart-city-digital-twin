"""B-End Spatial Site-Selection & HITL Approval HTTP API (`/api/siting/*`)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from server.http_client import get_http_client
from server.rag import get_rag_engine
from server.siting import (
    apply_hitl_decision,
    evaluate_site_selection,
    get_siting_catalog,
    get_siting_checkpointer,
    rollback_siting_checkpoint,
)

router = APIRouter(prefix="/api/siting", tags=["siting"])


class SitingEvaluateRequest(BaseModel):
    scenario: Literal["ev_charging", "coffee_retail"] = "ev_charging"
    candidates: list[str] = Field(default_factory=list, max_length=5)
    maxBudgetWan: float | None = Field(default=None, ge=5.0, le=5000.0)
    maxPaybackMonths: float | None = Field(default=None, ge=3.0, le=120.0)
    exclusionRadiusM: int | None = Field(default=None, ge=100, le=3000)
    maxCompetitorsInRadius: int | None = Field(default=None, ge=0, le=50)
    isochroneMinutes: int = Field(default=10, ge=5, le=30)
    gunCount: int = Field(default=12, ge=2, le=60)
    powerKw: int = Field(default=120, ge=60, le=480)
    storeAreaSqm: int = Field(default=45, ge=15, le=500)
    brandKeyword: str = Field(default="", max_length=40)
    threadId: str | None = Field(default=None, max_length=64)


class SitingHitlRequest(BaseModel):
    threadId: str = Field(min_length=1, max_length=64)
    action: Literal["recalculate", "approve", "reject"] = "recalculate"
    candidateId: str | None = Field(default=None, max_length=80)
    reviewerNote: str = Field(default="", max_length=300)
    overrides: dict[str, Any] = Field(default_factory=dict)
    idempotencyKey: str | None = Field(default=None, max_length=80)
    dryRun: bool = False


class SitingRollbackRequest(BaseModel):
    threadId: str = Field(min_length=1, max_length=64)
    checkpointId: str = Field(min_length=1, max_length=64)


@router.get("/catalog")
async def siting_catalog():
    return get_siting_catalog()


@router.post("/evaluate")
async def siting_evaluate(body: SitingEvaluateRequest):
    async with get_http_client() as client:
        return await evaluate_site_selection(
            body.model_dump(),
            rag=get_rag_engine(),
            checkpointer=get_siting_checkpointer(),
            client=client,
        )


@router.post("/hitl")
async def siting_hitl(body: SitingHitlRequest):
    try:
        return apply_hitl_decision(body.model_dump(), checkpointer=get_siting_checkpointer())
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/rollback")
async def siting_rollback(body: SitingRollbackRequest):
    try:
        return rollback_siting_checkpoint(
            body.threadId,
            body.checkpointId,
            checkpointer=get_siting_checkpointer(),
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc))


@router.get("/threads")
async def siting_threads(limit: int = Query(default=15, ge=1, le=50)):
    records = get_siting_checkpointer().list_threads(limit=limit)
    return {"threads": [r.summary() for r in records]}


@router.get("/threads/{thread_id}")
async def siting_thread_detail(thread_id: str):
    cp = get_siting_checkpointer()
    latest = cp.get_latest(thread_id)
    if not latest:
        raise HTTPException(404, "未找到该选址决策会话")
    return {
        "ok": True,
        "threadId": thread_id,
        "checkpointId": latest.checkpoint_id,
        "checkpoints": [r.summary() for r in cp.list_history(thread_id, limit=12)],
        **latest.state,
    }
