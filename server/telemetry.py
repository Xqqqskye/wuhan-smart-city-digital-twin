"""OpenTelemetry + In-Process Ring-Buffer Span Tracer (Arize Phoenix / OTLP ready).

Uses `opentelemetry-api` (already installed) so setting `OTEL_EXPORTER_OTLP_ENDPOINT`
(e.g. `http://127.0.0.1:4317` for Arize Phoenix) exports live spans automatically when
`opentelemetry-sdk` is present, while ALWAYS keeping a lightweight local span ring buffer
exposed via `GET /api/travel/traces` for zero-dependency observability.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace as otel_trace

_TRACER = otel_trace.get_tracer("wuhan.city.agent", "1.0.0")
_SPAN_LOCK = threading.RLock()
_SPANS: deque[dict[str, Any]] = deque(maxlen=300)
_OTLP_CONFIGURED = False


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
        except Exception:
            _OTLP_CONFIGURED = False
    return {
        "otlpEndpoint": endpoint or None,
        "otlpConfigured": _OTLP_CONFIGURED,
        "bufferedSpans": len(_SPANS),
    }


@contextmanager
def trace_span(name: str, attributes: dict[str, Any] | None = None, *, trace_id: str | None = None):
    """Record a span both to OpenTelemetry and to the local observability buffer."""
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
            for k, v in attrs.items():
                if isinstance(v, (str, int, float, bool)):
                    otel_span.set_attribute(k, v)
            record = {
                "traceId": tid,
                "spanId": span_id,
                "name": name,
                "startMs": start_ms,
                "durationMs": duration_ms,
                "status": status,
                "error": error_msg or None,
                "attributes": {k: v for k, v in attrs.items() if isinstance(v, (str, int, float, bool))},
            }
            with _SPAN_LOCK:
                _SPANS.append(record)


def recent_traces(limit: int = 50, name_prefix: str | None = None) -> dict[str, Any]:
    with _SPAN_LOCK:
        items = list(_SPANS)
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


def clear_traces() -> None:
    with _SPAN_LOCK:
        _SPANS.clear()
