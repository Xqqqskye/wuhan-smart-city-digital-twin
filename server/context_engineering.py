"""Context Engineering Runtime for Wuhan City & B-End Siting Agent.

Implements the three core production Context Engineering pillars:
1. Tool Output Offloading (ArtifactStore): Large tool outputs / spatial probes are
   offloaded to durable SQLite WAL storage and replaced in the LLM context with a
   compact pointer (`artifactId` + summary + section index), retrievable on demand.
2. Pinned-Fact Automatic Compaction (Working / Episodic / Semantic Memory):
   Extracts and pins hard numeric constraints (budget, payback months, radius, gun
   count, rent, dates, places) before dropping/summarizing older turns so Context Rot
   never loses business-critical numbers.
3. KV-Cache Friendly Prompt Prefix Construction:
   Separates the byte-stable static prefix (`systemPrompt` + canonical sorted tool
   schemas + stable history prefix) from volatile per-turn context (timestamps,
   live TMC pulse, per-turn RAG snippets, offloaded pointers), maximizing KV-Cache
   prefix reuse across multi-turn agent loops.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ARTIFACT_DB = BASE_DIR / "agent_artifacts.db"

_OFFLOAD_THRESHOLD_CHARS = 700

# Patterns for pinning critical numeric & entity constraints across compaction
_PIN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("budget", re.compile(r"(?:预算|总投|投资|上限|控制在|不超过|最多|¥|￥)\s*\d+(?:\.\d+)?\s*(?:万|万元|元|块)?")),
    ("payback", re.compile(r"(?:回本|回收期|周期)[^\n，。,；;]{0,6}\d+(?:\.\d+)?\s*(?:个月|月|年)")),
    ("scale", re.compile(r"\d+\s*(?:枪|根桩|kW|kw|KW|平|㎡|平米|天|日|人|间房)")),
    ("radius_comp", re.compile(r"(?:\d+\s*(?:m|米|km|公里|分钟)|竞品[^\n，。,；;]{0,6}\d+\s*个?)")),
    ("rent_grid", re.compile(r"(?:月租|坪租|租金|增容|变压器|电价|服务费)[^\n，。,；;]{0,8}\d+(?:\.\d+)?\s*(?:万|元|kVA|度)?")),
]

_PLACE_PIN_RE = re.compile(
    r"(?:光谷软件园|光谷广场|徐东商圈|徐东|汉口江汉路|江汉路|楚河汉街|王家湾|沌口经开永旺|沌口|武汉站杨春湖|武汉站|"
    r"黄鹤楼|东湖|湖北省博物馆|武汉大学|户部巷|昙华林|黎黄陂路|汉口江滩|归元寺|古德寺|木兰草原|青山印象城)"
)


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimator aligned with Qwen BPE (~1.5 CJK chars / ~4 ASCII chars per token)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(round(cjk / 1.45 + other / 3.8)))


class ArtifactStore:
    """Durable SQLite WAL store for offloaded tool outputs & subagent raw evidence."""

    def __init__(self, db_path: str | Path = ":memory:", max_items: int = 400):
        self.db_path = str(db_path)
        self.max_items = max(20, int(max_items))
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    sections_json TEXT NOT NULL,
                    raw_chars INTEGER NOT NULL,
                    pointer_chars INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_artifacts_thread ON artifacts (thread_id, created_at DESC)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def put(
        self,
        *,
        thread_id: str,
        tool_name: str,
        payload: Any,
        summary: str = "",
    ) -> dict[str, Any]:
        """Persist raw payload and return a compact pointer dict for the LLM context."""
        raw_json = json.dumps(payload, ensure_ascii=False, default=str)
        sections = list(payload.keys())[:12] if isinstance(payload, dict) else ["items"]
        if not summary:
            summary = self._auto_summarize(tool_name, payload)

        artifact_id = f"art_{uuid.uuid4().hex[:10]}"
        pointer = {
            "artifactId": artifact_id,
            "offloaded": True,
            "tool": tool_name,
            "summary": summary[:220],
            "sections": sections,
            "rawChars": len(raw_json),
            "hint": f"如需原始明细，请调用 read_artifact(artifact_id='{artifact_id}', section=...) 按节读取。",
        }
        pointer_chars = len(json.dumps(pointer, ensure_ascii=False))

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, thread_id, tool_name, summary, sections_json,
                    raw_chars, pointer_chars, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    thread_id or "default",
                    tool_name,
                    pointer["summary"],
                    json.dumps(sections, ensure_ascii=False),
                    len(raw_json),
                    pointer_chars,
                    raw_json,
                    time.time(),
                ),
            )
            self._conn.execute(
                "DELETE FROM artifacts WHERE artifact_id NOT IN ("
                "SELECT artifact_id FROM artifacts ORDER BY created_at DESC LIMIT ?)",
                (self.max_items,),
            )
            self._conn.commit()
        return pointer

    def _auto_summarize(self, tool_name: str, payload: Any) -> str:
        if isinstance(payload, dict):
            if "candidates" in payload and isinstance(payload["candidates"], list):
                names = [str(c.get("name") or "") for c in payload["candidates"][:4]]
                mode = (payload.get("verdict") or {}).get("decisionMode", "")
                return f"{tool_name} 返回 {len(payload['candidates'])} 个候选（{'、'.join(names)}），门控={mode}"
            if "places" in payload and isinstance(payload["places"], list):
                names = [str(p.get("name") or "") for p in payload["places"][:4]]
                return f"{tool_name} 返回 {len(payload['places'])} 个点位（{'、'.join(names)} 等）"
            if "summary" in payload and isinstance(payload["summary"], str):
                return payload["summary"][:200]
            keys = ", ".join(list(payload.keys())[:6])
            return f"{tool_name} 结构化输出（字段：{keys}）"
        if isinstance(payload, list):
            return f"{tool_name} 返回 {len(payload)} 条记录"
        return f"{tool_name} 输出（{len(str(payload))} 字符）"

    def read_section(
        self,
        artifact_id: str,
        *,
        section: str = "",
        query: str = "",
        max_chars: int = 1600,
    ) -> dict[str, Any]:
        """On-demand sectioned / keyword-filtered read of an offloaded Artifact."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?",
                (artifact_id.strip(),),
            ).fetchone()
        if not row:
            return {"ok": False, "error": f"未找到 Artifact: {artifact_id}"}

        payload = json.loads(row["payload_json"])
        target: Any = payload
        if section and isinstance(payload, dict):
            if section in payload:
                target = payload[section]
            else:
                # Allow dot-path traversal like `candidates.0.financial`
                cur: Any = payload
                for part in section.split("."):
                    if isinstance(cur, dict) and part in cur:
                        cur = cur[part]
                    elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                        cur = cur[int(part)]
                    else:
                        return {
                            "ok": False,
                            "error": f"未找到章节 '{section}'，可用顶层章节：{json.loads(row['sections_json'])}",
                        }
                target = cur

        if query:
            q = query.strip().lower()
            if isinstance(target, list):
                filtered = [item for item in target if q in json.dumps(item, ensure_ascii=False).lower()]
                target = filtered[:8]
            elif isinstance(target, dict):
                filtered_d = {k: v for k, v in target.items() if q in k.lower() or q in json.dumps(v, ensure_ascii=False).lower()}
                if filtered_d:
                    target = filtered_d

        serialized = json.dumps(target, ensure_ascii=False, default=str)
        truncated = len(serialized) > max_chars
        return {
            "ok": True,
            "artifactId": artifact_id,
            "tool": row["tool_name"],
            "section": section or "root",
            "truncated": truncated,
            "returnedChars": min(len(serialized), max_chars),
            "totalRawChars": row["raw_chars"],
            "content": serialized[:max_chars],
        }

    def list_for_thread(self, thread_id: str, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT artifact_id, tool_name, summary, sections_json, raw_chars, pointer_chars, created_at "
                "FROM artifacts WHERE thread_id = ? ORDER BY created_at DESC LIMIT ?",
                (thread_id, limit),
            ).fetchall()
        return [
            {
                "artifactId": r["artifact_id"],
                "tool": r["tool_name"],
                "summary": r["summary"],
                "sections": json.loads(r["sections_json"]),
                "rawChars": r["raw_chars"],
                "pointerChars": r["pointer_chars"],
                "compressionRatio": round(1.0 - (r["pointer_chars"] / max(1, r["raw_chars"])), 4),
            }
            for r in rows
        ]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(raw_chars), 0) AS raw_sum, "
                "COALESCE(SUM(pointer_chars), 0) AS ptr_sum FROM artifacts"
            ).fetchone()
        raw_sum = int(row["raw_sum"] or 0)
        ptr_sum = int(row["ptr_sum"] or 0)
        return {
            "artifactCount": int(row["n"] or 0),
            "totalRawChars": raw_sum,
            "totalPointerChars": ptr_sum,
            "savedChars": max(0, raw_sum - ptr_sum),
            "compressionPct": round((1.0 - ptr_sum / raw_sum) * 100.0, 1) if raw_sum > 0 else 0.0,
        }


_ARTIFACT_STORE: ArtifactStore | None = None


def get_artifact_store() -> ArtifactStore:
    global _ARTIFACT_STORE
    if _ARTIFACT_STORE is None:
        db_path = os.getenv("AGENT_ARTIFACT_DB") or str(DEFAULT_ARTIFACT_DB)
        _ARTIFACT_STORE = ArtifactStore(db_path)
    return _ARTIFACT_STORE


def set_artifact_store(store: ArtifactStore | None) -> None:
    global _ARTIFACT_STORE
    _ARTIFACT_STORE = store


def offload_tool_results(
    tool_results: list[dict[str, Any]],
    *,
    thread_id: str,
    store: ArtifactStore | None = None,
    threshold_chars: int = _OFFLOAD_THRESHOLD_CHARS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replace oversized tool outputs with compact Artifact pointers while keeping small outputs inline."""
    if not tool_results:
        return [], {"offloadedCount": 0, "rawChars": 0, "afterChars": 0, "savedPct": 0.0}

    art_store = store or get_artifact_store()
    compact_list: list[dict[str, Any]] = []
    raw_total = 0
    after_total = 0
    offloaded_count = 0

    for item in tool_results:
        item_json = json.dumps(item, ensure_ascii=False, default=str)
        raw_total += len(item_json)
        if len(item_json) > threshold_chars:
            tool_name = str(item.get("type") or item.get("tool") or "tool_output")
            pointer = art_store.put(
                thread_id=thread_id,
                tool_name=tool_name,
                payload=item,
                summary=str(item.get("summary") or ""),
            )
            compact_list.append(pointer)
            after_total += len(json.dumps(pointer, ensure_ascii=False))
            offloaded_count += 1
        else:
            compact_list.append(item)
            after_total += len(item_json)

    saved_pct = round((1.0 - after_total / raw_total) * 100.0, 1) if raw_total > 0 else 0.0
    return compact_list, {
        "offloadedCount": offloaded_count,
        "rawChars": raw_total,
        "afterChars": after_total,
        "savedPct": saved_pct,
    }


def extract_pinned_constraints(messages: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Extract critical numeric constraints & entity names that must survive history compaction."""
    pins: dict[str, list[str]] = {k: [] for k, _ in _PIN_PATTERNS}
    pins["places"] = []
    seen: set[str] = set()

    for m in messages:
        if m.get("role") != "user":
            continue
        text = str(m.get("content") or "")
        for key, pat in _PIN_PATTERNS:
            for match in pat.findall(text):
                val = match.strip()
                if val and val not in seen:
                    seen.add(val)
                    pins[key].append(val)
        for place in _PLACE_PIN_RE.findall(text):
            if place not in seen:
                seen.add(place)
                pins["places"].append(place)

    return {k: v[:6] for k, v in pins.items() if v}


def compact_history_with_pins(
    messages: list[dict[str, Any]],
    *,
    max_recent_messages: int = 8,
    max_chars_per_msg: int = 600,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compact long histories while preserving all pinned numeric/entity constraints from evicted turns.

    Returns (compacted_messages, compaction_meta).
    """
    clean_all = [
        {"role": str(m.get("role")), "content": str(m.get("content") or "").strip()}
        for m in messages
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
    ]
    raw_chars = sum(len(m["content"]) for m in clean_all)

    if len(clean_all) <= max_recent_messages:
        trimmed = [{"role": m["role"], "content": m["content"][:max_chars_per_msg]} for m in clean_all]
        return trimmed, {
            "triggered": False,
            "droppedCount": 0,
            "pinnedConstraints": extract_pinned_constraints(clean_all),
            "rawChars": raw_chars,
            "afterChars": sum(len(m["content"]) for m in trimmed),
        }

    evicted = clean_all[:-max_recent_messages]
    recent = clean_all[-max_recent_messages:]
    # Ensure recent window begins on a user turn
    while len(recent) > 1 and recent[0]["role"] != "user":
        evicted.append(recent.pop(0))

    evicted_pins = extract_pinned_constraints(evicted)
    all_pins = extract_pinned_constraints(clean_all)

    compacted: list[dict[str, Any]] = []
    if evicted_pins:
        pin_parts = [f"{k}: {', '.join(vals)}" for k, vals in evicted_pins.items()]
        compacted.append({
            "role": "user",
            "content": f"[历史约束锚定摘要 · 已压缩 {len(evicted)} 条旧消息] " + "；".join(pin_parts),
        })
        compacted.append({
            "role": "assistant",
            "content": "已牢记上述历史核心数值约束与候选实体，将在后续决策中严格遵守。",
        })

    for m in recent:
        c = m["content"]
        if len(c) > max_chars_per_msg:
            c = c[:max_chars_per_msg] + "…(已截断)"
        compacted.append({"role": m["role"], "content": c})

    after_chars = sum(len(m["content"]) for m in compacted)
    return compacted, {
        "triggered": True,
        "droppedCount": len(evicted),
        "pinnedConstraints": all_pins,
        "evictedPinsPreserved": evicted_pins,
        "rawChars": raw_chars,
        "afterChars": after_chars,
        "savedPct": round((1.0 - after_chars / max(1, raw_chars)) * 100.0, 1),
    }


def canonicalize_tool_schemas(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort tool schemas deterministically by function name so KV-Cache prefix never churns."""
    return sorted(
        tools,
        key=lambda t: str(((t.get("function") or {}).get("name")) or ""),
    )


def build_kv_cache_friendly_messages(
    *,
    static_system_prompt: str,
    history_messages: list[dict[str, Any]],
    volatile_context: dict[str, Any],
    bj_time_str: str,
    continuation_instruction: str = "",
    offloaded_tool_results: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, Any]]:
    """Split prompt into a byte-stable KV-Cache prefix + volatile trailing suffix.

    Key design (Anthropic / OpenAI / DashScope KV-Cache best practice):
    - `system_messages` contains ONLY the immutable specialist prompt (+ optional static
      continuation rubric). NO timestamps, NO live TMC/weather JSON, NO per-turn RAG!
    - All volatile per-turn context (timestamp, RAG hits, live pulse, offloaded tool pointers)
      is appended right before the current turn's user query, preserving 100% prefix match
      across multi-turn conversations and multi-step tool loops.
    """
    static_prefix: list[dict[str, str]] = [
        {"role": "system", "content": static_system_prompt.strip()},
    ]
    if continuation_instruction:
        static_prefix.append({"role": "system", "content": continuation_instruction.strip()})

    prefix_serialized = json.dumps(static_prefix, ensure_ascii=False, sort_keys=True)
    prefix_hash = hashlib.sha256(prefix_serialized.encode("utf-8")).hexdigest()[:16]

    volatile_block = {
        "bjTime": bj_time_str,
        **volatile_context,
    }
    volatile_text = f"[本轮实时上下文（动态后缀，不破坏前缀缓存）]\n{json.dumps(volatile_block, ensure_ascii=False)}"

    chat: list[dict[str, str]] = [dict(m) for m in history_messages]
    # Attach volatile context to the final user turn so all prior history stays byte-identical!
    if chat and chat[-1].get("role") == "user":
        last_user = chat[-1]["content"]
        chat[-1] = {"role": "user", "content": f"{volatile_text}\n\n[用户当前请求]\n{last_user}"}
    else:
        chat.append({"role": "user", "content": volatile_text})

    if offloaded_tool_results:
        chat.append({
            "role": "user",
            "content": f"[本轮已执行工具结果/Artifact指针]\n{json.dumps(offloaded_tool_results, ensure_ascii=False)[:4200]}",
        })

    # Compute exact token budget breakdown
    prefix_tokens = estimate_tokens(prefix_serialized)
    prior_history_tokens = sum(estimate_tokens(m["content"]) for m in history_messages[:-1])
    total_tokens = prefix_tokens + sum(estimate_tokens(m["content"]) for m in chat)
    cacheable_tokens = prefix_tokens + prior_history_tokens

    meta = {
        "staticPrefixHash": prefix_hash,
        "prefixTokens": prefix_tokens,
        "cacheablePrefixTokens": cacheable_tokens,
        "totalPromptTokensEst": total_tokens,
        "cacheablePrefixRatio": round(cacheable_tokens / max(1, total_tokens), 4),
    }
    return static_prefix, chat, meta


def measure_kv_cache_prefix_match(seq_a: list[dict[str, Any]], seq_b: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure exact shared message-prefix token reuse between turn N and turn N+1."""
    shared_tokens = 0
    total_b_tokens = sum(estimate_tokens(str(m.get("content") or "")) for m in seq_b)
    for ma, mb in zip(seq_a, seq_b):
        if ma.get("role") == mb.get("role") and ma.get("content") == mb.get("content"):
            shared_tokens += estimate_tokens(str(mb.get("content") or ""))
        else:
            break
    return {
        "sharedPrefixTokens": shared_tokens,
        "turnBTokens": total_b_tokens,
        "prefixReuseRatio": round(shared_tokens / max(1, total_b_tokens), 4),
    }
