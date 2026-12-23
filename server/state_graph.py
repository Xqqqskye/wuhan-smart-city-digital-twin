"""Lightweight, LangGraph-idiomatic StateGraph + SQLite Checkpointer.

Provides explicit directed graph execution, conditional routing, native
Human-in-the-Loop (HITL) interrupts (`interrupt_before`), durable SQLite
checkpointing keyed by `thread_id`, and time-travel rollback.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

END = "__end__"
INTERRUPT = "__interrupt__"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class CheckpointRecord:
    checkpoint_id: str
    thread_id: str
    parent_id: str | None
    step: int
    node: str
    next_node: str
    status: str  # "running" | "interrupted" | "completed"
    state: dict[str, Any]
    metadata: dict[str, Any]
    created_at: str

    def summary(self) -> dict[str, Any]:
        return {
            "checkpointId": self.checkpoint_id,
            "threadId": self.thread_id,
            "parentId": self.parent_id,
            "step": self.step,
            "node": self.node,
            "nextNode": self.next_node,
            "status": self.status,
            "metadata": self.metadata,
            "createdAt": self.created_at,
        }


@dataclass
class GraphRunResult:
    thread_id: str
    checkpoint_id: str
    status: str  # "interrupted" | "completed" | "halted_max_steps" | "halted_token_budget" | "halted_loop_detected"
    next_node: str
    state: dict[str, Any]
    visited_nodes: list[str]
    halt_reason: str | None = None


class SQLiteCheckpointer:
    """Thread-safe SQLite checkpointer storing graph snapshots per thread_id."""

    def __init__(self, db_path: str | Path = ":memory:", max_per_thread: int = 40):
        self.db_path = str(db_path)
        self.max_per_thread = max(2, int(max_per_thread))
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    checkpoint_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    parent_id TEXT,
                    step INTEGER NOT NULL,
                    node TEXT NOT NULL,
                    next_node TEXT NOT NULL,
                    status TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_checkpoints_thread_step "
                "ON checkpoints (thread_id, step DESC, created_at DESC)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_record(self, row: sqlite3.Row) -> CheckpointRecord:
        return CheckpointRecord(
            checkpoint_id=row["checkpoint_id"],
            thread_id=row["thread_id"],
            parent_id=row["parent_id"],
            step=row["step"],
            node=row["node"],
            next_node=row["next_node"],
            status=row["status"],
            state=json.loads(row["state_json"]),
            metadata=json.loads(row["metadata_json"]),
            created_at=row["created_at"],
        )

    def put(
        self,
        thread_id: str,
        node: str,
        next_node: str,
        status: str,
        state: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        parent_id: str | None = None,
        step: int | None = None,
    ) -> CheckpointRecord:
        with self._lock:
            if step is None:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(step), 0) AS max_step FROM checkpoints WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                step = int(row["max_step"]) + 1
            record = CheckpointRecord(
                checkpoint_id=uuid.uuid4().hex[:16],
                thread_id=thread_id,
                parent_id=parent_id,
                step=step,
                node=node,
                next_node=next_node,
                status=status,
                state=state,
                metadata=metadata or {},
                created_at=_utc_now(),
            )
            self._conn.execute(
                """
                INSERT INTO checkpoints (
                    checkpoint_id, thread_id, parent_id, step, node, next_node,
                    status, state_json, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.checkpoint_id,
                    record.thread_id,
                    record.parent_id,
                    record.step,
                    record.node,
                    record.next_node,
                    record.status,
                    json.dumps(_persistable(record.state), ensure_ascii=False, default=_json_default),
                    json.dumps(record.metadata, ensure_ascii=False, default=_json_default),
                    record.created_at,
                ),
            )
            self._conn.commit()
            self._prune(thread_id)
            return record

    def _prune(self, thread_id: str) -> None:
        """Bound storage: keep only the newest `max_per_thread` snapshots of each thread."""
        self._conn.execute(
            "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_id NOT IN ("
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id = ? "
            "ORDER BY step DESC, created_at DESC LIMIT ?)",
            (thread_id, thread_id, self.max_per_thread),
        )
        self._conn.commit()

    def get_latest(self, thread_id: str) -> CheckpointRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM checkpoints WHERE thread_id = ? "
                "ORDER BY step DESC, created_at DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def get_by_id(self, thread_id: str, checkpoint_id: str) -> CheckpointRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM checkpoints WHERE thread_id = ? AND checkpoint_id = ?",
                (thread_id, checkpoint_id),
            ).fetchone()
            return self._row_to_record(row) if row else None

    def list_history(self, thread_id: str, limit: int = 20) -> list[CheckpointRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM checkpoints WHERE thread_id = ? "
                "ORDER BY step DESC, created_at DESC LIMIT ?",
                (thread_id, limit),
            ).fetchall()
            return [self._row_to_record(row) for row in rows]

    def list_threads(self, limit: int = 20) -> list[CheckpointRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.* FROM checkpoints c
                INNER JOIN (
                    SELECT thread_id, MAX(step) AS max_step
                    FROM checkpoints
                    GROUP BY thread_id
                ) latest
                ON c.thread_id = latest.thread_id AND c.step = latest.max_step
                ORDER BY c.created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_record(row) for row in rows]


def _persistable(state: dict[str, Any]) -> dict[str, Any]:
    """Run-scoped keys prefixed with '_' stay in memory only and never reach SQLite."""
    return {key: value for key, value in state.items() if not str(key).startswith("_")}


def _json_default(value: Any) -> Any:
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return str(value)


NodeFunc = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]
RouterFunc = Callable[[dict[str, Any]], str]


class StateGraph:
    """Async directed state graph with conditional edges, HITL interrupts, and checkpointing."""

    def __init__(self, checkpointer: SQLiteCheckpointer | None = None):
        self.checkpointer = checkpointer
        self._nodes: dict[str, NodeFunc] = {}
        self._edges: dict[str, str] = {}
        self._conditional: dict[str, RouterFunc] = {}
        self._entry: str | None = None
        self._interrupt_before: set[str] = set()

    def add_node(self, name: str, fn: NodeFunc) -> StateGraph:
        self._nodes[name] = fn
        return self

    def add_edge(self, source: str, target: str) -> StateGraph:
        self._edges[source] = target
        return self

    def add_conditional_edges(self, source: str, router: RouterFunc) -> StateGraph:
        self._conditional[source] = router
        return self

    def set_entry_point(self, name: str) -> StateGraph:
        self._entry = name
        return self

    def compile(self, interrupt_before: list[str] | tuple[str, ...] = ()) -> StateGraph:
        if not self._entry or self._entry not in self._nodes:
            raise ValueError("StateGraph requires a valid entry point")
        self._interrupt_before = set(interrupt_before)
        return self

    def _next_node(self, node: str, state: dict[str, Any]) -> str:
        if node in self._conditional:
            return self._conditional[node](state)
        return self._edges.get(node, END)

    async def ainvoke(
        self,
        initial_state: dict[str, Any],
        *,
        thread_id: str | None = None,
        start_node: str | None = None,
        resume: bool = False,
        respect_interrupts: bool = True,
        metadata: dict[str, Any] | None = None,
        on_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        max_steps: int = 24,
        max_token_budget: int | None = None,
        max_repeat_node: int = 6,
    ) -> GraphRunResult:
        async def _emit(payload: dict[str, Any]) -> None:
            if on_event is not None:
                res = on_event(payload)
                if res is not None:
                    await res
        tid = thread_id or uuid.uuid4().hex[:16]
        parent_id: str | None = None
        state = dict(initial_state)

        if resume:
            if not self.checkpointer:
                raise RuntimeError("Resume requires a checkpointer")
            latest = self.checkpointer.get_latest(tid)
            if latest is None:
                raise KeyError(f"Unknown thread_id: {tid}")
            parent_id = latest.checkpoint_id
            merged = dict(latest.state)
            merged.update(state)
            state = merged
            current = start_node or (latest.next_node if latest.next_node not in {END, INTERRUPT} else self._entry)
        else:
            if self.checkpointer:
                latest = self.checkpointer.get_latest(tid)
                if latest:
                    parent_id = latest.checkpoint_id
            current = start_node or self._entry

        visited: list[str] = []
        last_checkpoint_id = parent_id or ""
        first_node = True
        sig_counts: dict[str, int] = {}

        for step_idx in range(max_steps):
            if not current or current == END:
                break
            # Anti-infinite-loop detection on repeated (node, step-signature)
            step_sig = f"{current}:{state.get('_loop_signature', '')}"
            sig_counts[step_sig] = sig_counts.get(step_sig, 0) + 1
            if max_repeat_node > 0 and sig_counts[step_sig] > max_repeat_node:
                reason = f"loop_detected:{current} repeated >{max_repeat_node}x"
                state["_halt_reason"] = reason
                if self.checkpointer:
                    rec = self.checkpointer.put(
                        tid,
                        node=current,
                        next_node=END,
                        status="halted_loop_detected",
                        state=state,
                        metadata={**(metadata or {}), "halt_reason": reason, "visited": list(visited)},
                        parent_id=parent_id,
                    )
                    last_checkpoint_id = rec.checkpoint_id
                await _emit({"type": "guard_halt", "reason": reason, "node": current})
                return GraphRunResult(
                    thread_id=tid,
                    checkpoint_id=last_checkpoint_id,
                    status="halted_loop_detected",
                    next_node=END,
                    state=state,
                    visited_nodes=visited,
                    halt_reason=reason,
                )

            # Pause before interrupt_before nodes unless we are explicitly resuming at this node.
            if respect_interrupts and current in self._interrupt_before and not (resume and first_node):
                if self.checkpointer:
                    rec = self.checkpointer.put(
                        tid,
                        node=visited[-1] if visited else current,
                        next_node=current,
                        status="interrupted",
                        state=state,
                        metadata={**(metadata or {}), "label": f"等待确认（中断于 {current}）"},
                        parent_id=parent_id,
                    )
                    last_checkpoint_id = rec.checkpoint_id
                return GraphRunResult(
                    thread_id=tid,
                    checkpoint_id=last_checkpoint_id,
                    status="interrupted",
                    next_node=current,
                    state=state,
                    visited_nodes=visited,
                )

            first_node = False
            await _emit({"type": "node_start", "node": current})
            node_fn = self._nodes[current]
            update = await node_fn(state)
            if update:
                state.update(update)
            visited.append(current)
            await _emit({"type": "node_end", "node": current})

            # Token-budget circuit breaker
            tokens_used = int(state.get("_tokens_used") or 0)
            if max_token_budget is not None and tokens_used > max_token_budget:
                reason = f"token_budget_exceeded:{tokens_used}>{max_token_budget}"
                state["_halt_reason"] = reason
                if self.checkpointer:
                    rec = self.checkpointer.put(
                        tid,
                        node=current,
                        next_node=END,
                        status="halted_token_budget",
                        state=state,
                        metadata={**(metadata or {}), "halt_reason": reason, "visited": list(visited)},
                        parent_id=parent_id,
                    )
                    last_checkpoint_id = rec.checkpoint_id
                await _emit({"type": "guard_halt", "reason": reason, "node": current})
                return GraphRunResult(
                    thread_id=tid,
                    checkpoint_id=last_checkpoint_id,
                    status="halted_token_budget",
                    next_node=END,
                    state=state,
                    visited_nodes=visited,
                    halt_reason=reason,
                )

            nxt = self._next_node(current, state)

            if self.checkpointer and (nxt == END or nxt in self._interrupt_before):
                status = "completed" if nxt == END else "interrupted"
                rec = self.checkpointer.put(
                    tid,
                    node=current,
                    next_node=nxt,
                    status=status,
                    state=state,
                    metadata={**(metadata or {}), "visited": list(visited)},
                    parent_id=parent_id,
                )
                parent_id = rec.checkpoint_id
                last_checkpoint_id = rec.checkpoint_id
                if status == "interrupted" and respect_interrupts:
                    return GraphRunResult(
                        thread_id=tid,
                        checkpoint_id=last_checkpoint_id,
                        status="interrupted",
                        next_node=nxt,
                        state=state,
                        visited_nodes=visited,
                    )

            current = nxt
            if step_idx == max_steps - 1 and current and current != END:
                reason = f"max_steps_exceeded:{max_steps}"
                state["_halt_reason"] = reason
                if self.checkpointer:
                    rec = self.checkpointer.put(
                        tid,
                        node=visited[-1] if visited else current,
                        next_node=current,
                        status="halted_max_steps",
                        state=state,
                        metadata={**(metadata or {}), "halt_reason": reason, "visited": list(visited)},
                        parent_id=parent_id,
                    )
                    last_checkpoint_id = rec.checkpoint_id
                await _emit({"type": "guard_halt", "reason": reason, "node": current})
                return GraphRunResult(
                    thread_id=tid,
                    checkpoint_id=last_checkpoint_id,
                    status="halted_max_steps",
                    next_node=current,
                    state=state,
                    visited_nodes=visited,
                    halt_reason=reason,
                )

        return GraphRunResult(
            thread_id=tid,
            checkpoint_id=last_checkpoint_id,
            status="completed",
            next_node=END,
            state=state,
            visited_nodes=visited,
        )
