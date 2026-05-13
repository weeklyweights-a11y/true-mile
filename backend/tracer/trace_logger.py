"""Persistent trace-event logging to the ``trace_log`` table.

Phase 2 shipped a thin :func:`log_trace`. Phase 3 extends it with:

* an in-memory buffer scoped per disruption flow so the supervisor can return
  the live ordered trace as part of the API response (without an extra SELECT),
* auto-computed ``duration_ms`` when a ``completed`` event arrives without one
  (we look up the most recent matching ``started`` row for the same component
  and disruption_id),
* :func:`start_flow` / :func:`end_flow` to mark the active flow id, and
* :func:`get_trace_for_disruption` / :func:`get_current_trace` read helpers.

Failures inside :func:`log_trace` are still swallowed and re-raised only as
WARNING-level logs so a trace insert problem never aborts the user-facing
disruption response.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from backend.database import execute_query, execute_query_one, execute_write
from backend.models import TraceComponent, TraceEventType


log = logging.getLogger("backend.tracer")


# Module-level state ----------------------------------------------------------

# disruption_id -> ordered list of trace dicts. A dict (not deque) so multiple
# flows in the same process lifecycle stay queryable by id even after end_flow.
_in_memory_traces: dict[int, list[dict[str, Any]]] = {}

# The id of the disruption flow currently being processed by the supervisor.
# get_current_trace() reads from this. None when no flow is active.
_active_disruption_id: int | None = None


def start_flow(disruption_id: int) -> None:
    """Mark ``disruption_id`` as the active flow and reset its in-memory trace."""
    global _active_disruption_id
    _active_disruption_id = disruption_id
    _in_memory_traces[disruption_id] = []


def end_flow() -> None:
    """Clear the active flow marker; keeps the buffered trace queryable later."""
    global _active_disruption_id
    _active_disruption_id = None


def get_current_trace() -> list[dict[str, Any]]:
    """Return the ordered in-memory trace for the active flow, or [] if none."""
    if _active_disruption_id is None:
        return []
    return list(_in_memory_traces.get(_active_disruption_id, []))


async def get_trace_for_disruption(disruption_id: int) -> list[dict[str, Any]]:
    """Return the persisted, ordered trace for a disruption from SQLite."""
    rows = await execute_query(
        "SELECT id, disruption_id, timestamp, component, event_type, message, "
        "details_json, duration_ms FROM trace_log "
        "WHERE disruption_id = ? ORDER BY id",
        (disruption_id,),
    )
    return [dict(row) for row in rows]


async def _auto_duration_ms(
    component: str, disruption_id: int, completed_at: datetime
) -> int | None:
    """Diff completed_at against the most recent matching started row's timestamp."""
    row = await execute_query_one(
        "SELECT timestamp FROM trace_log "
        "WHERE component = ? AND disruption_id = ? AND event_type = 'started' "
        "ORDER BY id DESC LIMIT 1",
        (component, disruption_id),
    )
    if row is None:
        return None
    try:
        started_at = datetime.fromisoformat(row["timestamp"])
    except (ValueError, TypeError):
        return None
    delta = completed_at - started_at
    return max(int(delta.total_seconds() * 1000), 0)


async def log_trace(
    component: TraceComponent,
    event_type: TraceEventType,
    message: str,
    *,
    disruption_id: int | None = None,
    details: dict[str, Any] | None = None,
    duration_ms: int | None = None,
) -> int:
    """Persist a single trace_log row and mirror it into the in-memory buffer.

    Returns the lastrowid (or 0 on failure). The function is best-effort: a DB
    error logs a WARNING and returns 0 so the caller's flow keeps running.
    """
    now = datetime.now()
    timestamp = now.isoformat(timespec="seconds")
    component_value = component.value
    event_value = event_type.value

    if (
        event_type == TraceEventType.COMPLETED
        and duration_ms is None
        and disruption_id is not None
    ):
        duration_ms = await _auto_duration_ms(component_value, disruption_id, now)

    details_json = json.dumps(details, default=str) if details else None
    sql = (
        "INSERT INTO trace_log (disruption_id, timestamp, component, "
        "event_type, message, details_json, duration_ms) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    params = (
        disruption_id, timestamp, component_value, event_value,
        message, details_json, duration_ms,
    )
    try:
        row_id = await execute_write(sql, params)
    except Exception as exc:
        log.warning("trace_log insert failed: %s", exc)
        row_id = 0

    if disruption_id is not None:
        entry = {
            "id": row_id,
            "disruption_id": disruption_id,
            "timestamp": timestamp,
            "component": component_value,
            "event_type": event_value,
            "message": message,
            "details_json": details_json,
            "duration_ms": duration_ms,
        }
        _in_memory_traces.setdefault(disruption_id, []).append(entry)
    return row_id
