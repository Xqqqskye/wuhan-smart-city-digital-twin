"""OpenTelemetry + SQLite Persistent Span Tracer & Cost Analytics (Arize Phoenix / OTLP ready).

Records every Supervisor / Spatial / Travel / RAG / MCP span into:
1. OpenTelemetry (`opentelemetry-api`, auto-exports via OTLP if `OTEL_EXPORTER_OTLP_ENDPOINT` is set)
2. In-process ring buffer (fast zero-I/O reads)
3. Durable SQLite WAL table (`server/agent_traces.db`) with P50/P95 latency & DashScope CNY cost reports
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from opentelemetry import trace as otel_trace

logger = logging.getLogger("travel.telemetry")

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_TRACE_DB = BASE_DIR / "agent_traces.db"

_TRACER = otel_trace.get_tracer("wuhan.city.agent", "1.1.0")
_SPAN_LOCK = threading.RLock()
_SPANS: deque[dict[str, Any]] = deque(maxlen=400)
_OTLP_CONFIGURED = False
_TRACE_CONN: sqlite3.Connection | None = None
_TRACE_DB_PATH: str = str(os.getenv("AGENT_TRACE_DB") or DEFAULT_TRACE_DB)

# DashScope official pricing reference (CNY per 1K tokens)
MODEL_PRICING_CNY_PER_1K: dict[str, tuple[float, float]] = {
    "qwen-plus": (0.0008, 0.0020),
    "qwen-turbo": (0.0003, 0.0006),
    "qwen-max": (0.0024, 0.0096),
    "text-embedding-v3": (0.0007, 0.0),
}


def estimate_llm_cost_cny(model: str, prompt_tokens: int = 0, completion_tokens: int = 0) -> float:
    """Estimate LLM cost in CNY using DashScope per-1K-token reference rates."""
    in_rate, out_rate = MODEL_PRICING_CNY_PER_1K.get((model or "qwen-plus").strip(), (0.0008, 0.0020))
    return round((max(0, prompt_tokens) * in_rate + max(0, completion_tokens) * out_rate) / 1000.0, 6)


def _get_trace_conn() -> sqlite3.Connection:
    global _TRACE_CONN
    if _TRACE_CONN is None:
        if _TRACE_DB_PATH != ":memory:":
            Path(_TRACE_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(_TRACE_DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trace_spans (
                span_id TEXT PRIMARY KEY,
                trace_id TEXT NOT NULL,
                name TEXT NOT NULL,
                start_ms REAL NOT NULL,
                duration_ms REAL NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cost_cny REAL NOT NULL DEFAULT 0.0,
                attributes_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_spans_start ON trace_spans (start_ms DESC);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_spans_tid ON trace_spans (trace_id);")
        conn.commit()
        _TRACE_CONN = conn
    return _TRACE_CONN


def set_trace_db_path(path: str | Path) -> None:
    """Re-point SQLite trace storage (useful for isolated unit tests with ':memory:')."""
    global _TRACE_CONN, _TRACE_DB_PATH
    with _SPAN_LOCK:
        if _TRACE_CONN is not None:
            try:
                _TRACE_CONN.close()
            except Exception:
                pass
            _TRACE_CONN = None
        _TRACE_DB_PATH = str(path)
        _SPANS.clear()


def configure_telemetry() -> dict[str, Any]:
    """Optionally wire OTLP exporter (e.g. Arize Phoenix) if env + SDK are available."""
    global _OTLP_CONFIGURED
    endpoint = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    if endpoint and not _OTLP_CONFIGURED:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider = TracerProvider(resource=Resource.create({"service.name": "wuhan-city-agent"}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
            otel_trace.set_tracer_provider(provider)
            _OTLP_CONFIGURED = True
        except Exception as exc:
            logger.warning("OTLP exporter setup failed (%s): %r", endpoint, exc)
            _OTLP_CONFIGURED = False
    return {
        "otlpEndpoint": endpoint or None,
        "otlpConfigured": _OTLP_CONFIGURED,
        "bufferedSpans": len(_SPANS),
        "sqliteDb": _TRACE_DB_PATH,
    }


@contextmanager
def trace_span(name: str, attributes: dict[str, Any] | None = None, *, trace_id: str | None = None):
    """Record a span to OpenTelemetry, in-memory ring buffer, and durable SQLite storage."""
    span_id = uuid.uuid4().hex[:16]
    tid = trace_id or uuid.uuid4().hex
    attrs = dict(attributes or {})
    start_ms = round(time.time() * 1000, 1)
    t0 = time.monotonic()
    status = "ok"
    error_msg = ""

    with _TRACER.start_as_current_span(name) as otel_span:
        for k, v in attrs.items():
            if isinstance(v, (str, int, float, bool)):
                otel_span.set_attribute(k, v)
        try:
            yield attrs
        except Exception as exc:
            status = "error"
            error_msg = repr(exc)[:240]
            otel_span.set_attribute("error", True)
            raise
        finally:
            duration_ms = round((time.monotonic() - t0) * 1000, 1)
            prompt_tokens = int(attrs.get("prompt_tokens") or 0)
            completion_tokens = int(attrs.get("completion_tokens") or 0)
            model_name = str(attrs.get("model") or os.getenv("QWEN_MODEL") or "qwen-plus")
            cost_cny = estimate_llm_cost_cny(model_name, prompt_tokens, completion_tokens) if (prompt_tokens or completion_tokens) else 0.0
            if cost_cny:
                attrs["cost_cny"] = cost_cny
            for k, v in attrs.items():
                if isinstance(v, (str, int, float, bool)):
                    otel_span.set_attribute(k, v)
            clean_attrs = {k: v for k, v in attrs.items() if isinstance(v, (str, int, float, bool))}
            record = {
                "traceId": tid,
                "spanId": span_id,
                "name": name,
                "startMs": start_ms,
                "durationMs": duration_ms,
                "status": status,
                "error": error_msg or None,
                "promptTokens": prompt_tokens,
                "completionTokens": completion_tokens,
                "costCny": cost_cny,
                "attributes": clean_attrs,
            }
            with _SPAN_LOCK:
                _SPANS.append(record)
                try:
                    conn = _get_trace_conn()
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO trace_spans (
                            span_id, trace_id, name, start_ms, duration_ms, status, error,
                            prompt_tokens, completion_tokens, cost_cny, attributes_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            span_id, tid, name, start_ms, duration_ms, status, error_msg or None,
                            prompt_tokens, completion_tokens, cost_cny,
                            json.dumps(clean_attrs, ensure_ascii=False),
                        ),
                    )
                    # Keep table bounded at 2000 latest spans
                    conn.execute(
                        "DELETE FROM trace_spans WHERE span_id NOT IN ("
                        "SELECT span_id FROM trace_spans ORDER BY start_ms DESC LIMIT 2000)"
                    )
                    conn.commit()
                except Exception as exc:
                    logger.debug("trace span pruning skipped: %r", exc)


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * p))))
    return round(sorted_vals[idx], 1)


def recent_traces(limit: int = 50, name_prefix: str | None = None) -> dict[str, Any]:
    with _SPAN_LOCK:
        items = list(_SPANS)
        if not items:
            try:
                conn = _get_trace_conn()
                rows = conn.execute(
                    "SELECT * FROM trace_spans ORDER BY start_ms DESC LIMIT ?",
                    (max(1, min(limit * 2, 300)),),
                ).fetchall()
                items = [
                    {
                        "traceId": r["trace_id"],
                        "spanId": r["span_id"],
                        "name": r["name"],
                        "startMs": r["start_ms"],
                        "durationMs": r["duration_ms"],
                        "status": r["status"],
                        "error": r["error"],
                        "promptTokens": r["prompt_tokens"],
                        "completionTokens": r["completion_tokens"],
                        "costCny": r["cost_cny"],
                        "attributes": json.loads(r["attributes_json"] or "{}"),
                    }
                    for r in reversed(rows)
                ]
            except Exception as exc:
                logger.warning("reading persisted trace spans failed: %r", exc)
                items = []
    if name_prefix:
        items = [s for s in items if s["name"].startswith(name_prefix)]
    items = items[-max(1, min(limit, 200)):]
    items.reverse()
    avg_ms = round(sum(s["durationMs"] for s in items) / len(items), 1) if items else 0.0
    return {
        "otlpEndpoint": (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip() or None,
        "otlpConfigured": _OTLP_CONFIGURED,
        "count": len(items),
        "avgDurationMs": avg_ms,
        "spans": items,
    }


def trace_report(limit: int = 200) -> dict[str, Any]:
    """Generate aggregated P50/P95 latency, error rate, and LLM token/CNY cost report from SQLite."""
    with _SPAN_LOCK:
        try:
            conn = _get_trace_conn()
            rows = conn.execute(
                "SELECT * FROM trace_spans ORDER BY start_ms DESC LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
        except Exception as exc:
            logger.warning("reading trace report rows failed: %r", exc)
            rows = []

    by_node: dict[str, list[dict[str, Any]]] = {}
    total_prompt = 0
    total_completion = 0
    total_cost = 0.0
    error_count = 0
    trace_ids: set[str] = set()

    for r in rows:
        item = {
            "durationMs": float(r["duration_ms"]),
            "status": r["status"],
            "promptTokens": int(r["prompt_tokens"] or 0),
            "completionTokens": int(r["completion_tokens"] or 0),
            "costCny": float(r["cost_cny"] or 0.0),
        }
        by_node.setdefault(r["name"], []).append(item)
        trace_ids.add(r["trace_id"])
        total_prompt += item["promptTokens"]
        total_completion += item["completionTokens"]
        total_cost += item["costCny"]
        if item["status"] != "ok":
            error_count += 1

    node_stats = []
    for name, bucket in sorted(by_node.items()):
        durs = sorted(x["durationMs"] for x in bucket)
        errs = sum(1 for x in bucket if x["status"] != "ok")
        node_stats.append({
            "node": name,
            "calls": len(bucket),
            "errorRate": round(errs / len(bucket), 4),
            "avgMs": round(sum(durs) / len(durs), 1),
            "p50Ms": _percentile(durs, 0.50),
            "p95Ms": _percentile(durs, 0.95),
            "tokens": sum(x["promptTokens"] + x["completionTokens"] for x in bucket),
            "costCny": round(sum(x["costCny"] for x in bucket), 6),
        })

    return {
        "totalSpans": len(rows),
        "uniqueTraces": len(trace_ids),
        "errorCount": error_count,
        "totalPromptTokens": total_prompt,
        "totalCompletionTokens": total_completion,
        "totalTokens": total_prompt + total_completion,
        "totalCostCny": round(total_cost, 6),
        "nodes": node_stats,
    }


def get_trace_tree(trace_id: str) -> dict[str, Any] | None:
    """Return all spans for a single trace_id ordered chronologically as a replayable execution tree."""
    tid = (trace_id or "").strip()
    if not tid:
        return None
    with _SPAN_LOCK:
        try:
            conn = _get_trace_conn()
            rows = conn.execute(
                "SELECT * FROM trace_spans WHERE trace_id = ? ORDER BY start_ms ASC",
                (tid,),
            ).fetchall()
        except Exception as exc:
            logger.warning("reading trace tree failed: %r", exc)
            rows = []
    if not rows:
        return None
    spans = [
        {
            "spanId": r["span_id"],
            "name": r["name"],
            "startMs": r["start_ms"],
            "durationMs": r["duration_ms"],
            "status": r["status"],
            "error": r["error"],
            "promptTokens": r["prompt_tokens"],
            "completionTokens": r["completion_tokens"],
            "costCny": r["cost_cny"],
            "attributes": json.loads(r["attributes_json"] or "{}"),
        }
        for r in rows
    ]
    total_ms = round(sum(s["durationMs"] for s in spans), 1)
    total_tokens = sum(s["promptTokens"] + s["completionTokens"] for s in spans)
    total_cost = round(sum(s["costCny"] for s in spans), 6)
    return {
        "traceId": tid,
        "spanCount": len(spans),
        "totalDurationMs": total_ms,
        "totalTokens": total_tokens,
        "totalCostCny": total_cost,
        "hasErrors": any(s["status"] != "ok" for s in spans),
        "spans": spans,
    }


def clear_traces() -> None:
    with _SPAN_LOCK:
        _SPANS.clear()
        try:
            conn = _get_trace_conn()
            conn.execute("DELETE FROM trace_spans;")
            conn.commit()
        except Exception as exc:
            logger.warning("clearing trace spans failed: %r", exc)
