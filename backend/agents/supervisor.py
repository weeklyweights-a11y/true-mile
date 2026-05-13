"""LangGraph supervisor — orchestrates the five Phase 3 agents + HITL gate.

The graph runs the trigger flow (apply_disruption -> replanning -> detect_gaps
-> [market_intel, load_scout, broker_outreach] -> await_approval) and stops at
the human-in-the-loop gate. Approve/reject/override resume the flow by calling
:func:`handle_approval`, which directly invokes ``finalize_node`` (or for
reject, runs the ``pick_next`` -> ``broker_outreach`` -> ``await_approval``
mini-loop) without going through the compiled graph again.

The HITL gate uses ``disruption_log.dispatch_state_json`` rather than
LangGraph's built-in checkpointer so the persisted state survives process
restarts and the JSON can be inspected directly. See plan "Two-phase graph
execution" decision.

Every node body is wrapped by :func:`_with_trace` so every START / COMPLETE
auto-emits a trace_log row with ``duration_ms`` and the supervisor's response
always carries the live ordered trace via ``state['trace_log']``. The wrapper
also catches broad ``Exception`` (per .cursorrules) so an LLM hiccup or DB
blip never 500s the whole pipeline — the apply_disruption_node case re-raises
because if the engine fails, downstream agents have nothing to chew on.
"""

from __future__ import annotations

import functools
import json
import logging
import traceback
from datetime import datetime
from typing import Any, Awaitable, Callable

from langgraph.graph import END, StateGraph

from backend.agents._data import (
    fetch_carrier_settings,
    fetch_driver,
    fetch_market_conditions_by_city,
)
from backend.agents.broker_outreach import broker_outreach_node
from backend.agents.load_scout import load_scout_node
from backend.agents.market_intel import market_intel_node
from backend.agents.replanning import replanning_node
from backend.agents.state import DispatchState, empty_state
from backend.config import MAX_DRIVING_HOURS
from backend.database import execute_query, execute_query_one, execute_write
from backend.drive_times import DRIVE_TIMES, get_drive_time
from backend.evals.override_tracker import log_override
from backend.evals.quality_scorer import grade_decision
from backend.guardrails import _log_guardrail
from backend.guardrails.cascade_check import check_cascade_impact
from backend.guardrails.profitability import check_profitability_floor
from backend.models import (
    DisruptionRequest,
    DisruptionType,
    TraceComponent,
    TraceEventType,
)
from backend.optimizer import engine as engine_module
from backend.seed import current_week_monday
from backend.tracer.trace_logger import (
    end_flow,
    get_current_trace,
    log_trace,
    start_flow,
)


log = logging.getLogger("backend.agents.supervisor")

NodeFn = Callable[[DispatchState], Awaitable[DispatchState]]


# ---------------------------------------------------------------------------
# Trace decorator
# ---------------------------------------------------------------------------

def _with_trace(component: TraceComponent) -> Callable[[NodeFn], NodeFn]:
    """Wrap a node body with started/completed traces + error handling.

    .cursorrules layer-100 mandates "handle node failures gracefully — log
    error, skip to next viable step, never crash". On exception we log an
    ERROR trace, append to ``state['errors']``, refresh ``state['trace_log']``,
    and return state unchanged so downstream nodes still run. The
    ``apply_disruption_node`` is the one exception: an engine failure leaves
    nothing for downstream agents, so its wrapper re-raises after logging.
    """
    def wrap(fn: NodeFn) -> NodeFn:
        @functools.wraps(fn)
        async def inner(state: DispatchState) -> DispatchState:
            disruption_id = state.get("disruption_id") or None
            await log_trace(
                component, TraceEventType.STARTED,
                f"node {fn.__name__} started",
                disruption_id=disruption_id,
            )
            try:
                state = await fn(state)
            except Exception as exc:
                tb = traceback.format_exc()
                log.warning(
                    "node %s failed: %s\n%s", fn.__name__, exc, tb,
                )
                await log_trace(
                    component, TraceEventType.ERROR,
                    f"node {fn.__name__} failed: {exc}",
                    disruption_id=disruption_id,
                    details={"traceback": tb},
                )
                state.setdefault("errors", []).append(
                    {"component": component.value, "error": str(exc)}
                )
                state["trace_log"] = list(get_current_trace())
                if fn.__name__ == "apply_disruption_node":
                    raise
                return state
            await log_trace(
                component, TraceEventType.COMPLETED,
                f"node {fn.__name__} completed",
                disruption_id=disruption_id,
            )
            state["trace_log"] = list(get_current_trace())
            return state
        return inner
    return wrap


# ---------------------------------------------------------------------------
# DB helpers (engine inputs / persistence — adapted from main.py for in-graph use)
# ---------------------------------------------------------------------------

async def _load_engine_inputs() -> dict[str, Any]:
    """Fetch the six inputs reoptimize_schedule expects, plus drive_times."""
    drivers = [dict(r) for r in await execute_query("SELECT * FROM drivers")]
    trucks = [dict(r) for r in await execute_query("SELECT * FROM trucks")]
    loads = [dict(r) for r in await execute_query(
        "SELECT * FROM loads WHERE status IN ('assigned', 'unassigned')"
    )]
    schedule = [dict(r) for r in await execute_query("SELECT * FROM schedule")]
    cs_row = await execute_query_one("SELECT * FROM carrier_settings WHERE id = 1")
    market = [dict(r) for r in await execute_query("SELECT * FROM market_conditions")]
    return {
        "drivers": drivers, "trucks": trucks, "loads": loads,
        "schedule": schedule, "carrier_settings": dict(cs_row) if cs_row else {},
        "market_conditions": market, "drive_times": DRIVE_TIMES,
    }


async def _snapshot_original_schedule() -> list[dict[str, Any]]:
    """Snapshot schedule + load fields BEFORE the engine mutates anything."""
    rows = await execute_query(
        "SELECT s.id AS schedule_id, s.driver_id, s.load_id, s.status, "
        "s.assigned_at, s.original_driver_id, s.reassignment_reason, "
        "l.origin_city, l.origin_state, l.dest_city, l.dest_state, "
        "l.pickup_time, l.delivery_time "
        "FROM schedule s JOIN loads l ON l.id = s.load_id"
    )
    return [dict(r) for r in rows]


async def _persist_disruption_mutations(
    driver_id: int, disruption_type: str, context: dict[str, Any]
) -> None:
    """Apply direct mutations the disruption itself implies (truck/driver/load)."""
    if disruption_type == DisruptionType.TRUCK_BREAKDOWN.value:
        await execute_write(
            "UPDATE trucks SET status = 'breakdown' WHERE current_driver_id = ?",
            (driver_id,),
        )
    elif disruption_type == DisruptionType.DRIVER_SICK.value:
        await execute_write(
            "UPDATE drivers SET status = 'sick' WHERE id = ?", (driver_id,),
        )
    elif disruption_type == DisruptionType.HOME_TIME_CHANGE.value:
        await execute_write(
            "UPDATE drivers SET home_time_deadline = ? WHERE id = ?",
            (context["new_deadline"], driver_id),
        )
    elif disruption_type == DisruptionType.PICKUP_RESCHEDULE.value:
        await execute_write(
            "UPDATE loads SET pickup_time = ? WHERE id = ?",
            (context["new_pickup_time"], int(context["load_id"])),
        )


async def _persist_schedule_changes(result: dict[str, Any]) -> None:
    """Transition disrupted rows; insert new rows for reassignments."""
    reassignments = {int(r["load_id"]): r for r in result["reassignments"]}
    expanded = {int(x) for x in result["expanded_disrupted_load_ids"]}
    new_assigned_at = datetime.now().isoformat(timespec="seconds")
    for load_id in expanded:
        if load_id in reassignments:
            r = reassignments[load_id]
            await execute_write(
                "UPDATE schedule SET status = 'reassigned' "
                "WHERE load_id = ? AND status = 'planned' AND driver_id = ?",
                (load_id, int(r["original_driver_id"])),
            )
            await execute_write(
                "INSERT INTO schedule (driver_id, load_id, status, assigned_at, "
                "completed_at, original_driver_id, reassignment_reason) "
                "VALUES (?, ?, 'planned', ?, NULL, ?, ?)",
                (int(r["new_driver_id"]), load_id, new_assigned_at,
                 int(r["original_driver_id"]), str(r["reason"])),
            )
        else:
            await execute_write(
                "UPDATE schedule SET status = 'disrupted' "
                "WHERE load_id = ? AND status = 'planned'",
                (load_id,),
            )


async def _persist_loads_status(result: dict[str, Any]) -> None:
    """Flip loads.status to 'unassigned' for every load with no reassignment."""
    unassigned_ids = {int(u["load_id"]) for u in result["unassigned_loads"]}
    for load_id in unassigned_ids:
        await execute_write(
            "UPDATE loads SET status = 'unassigned' WHERE id = ?", (load_id,),
        )


def _serialize_engine_result(result: dict[str, Any]) -> str:
    """Render engine result subset persisted to disruption_log.reassignments_json."""
    return json.dumps({
        "reassignments": result["reassignments"],
        "open_gaps": result["open_gaps"],
        "unassigned_loads": [
            {
                "load_id": u["load_id"],
                "attempted_driver_ids": u["attempted_driver_ids"],
                "constraint_failures_by_driver": {
                    str(d_id): [
                        {"passed": r.passed,
                         "constraint_name": r.constraint_name,
                         "explanation": r.explanation}
                        for r in results
                    ]
                    for d_id, results in u["constraint_failures_by_driver"].items()
                },
            }
            for u in result["unassigned_loads"]
        ],
    }, default=str)


async def _persist_disruption_log_update(
    disruption_id: int, result: dict[str, Any],
) -> None:
    """Stamp resolved_at, reassignments_json, cascade_count on the row."""
    await execute_write(
        "UPDATE disruption_log SET resolved_at = ?, "
        "reassignments_json = ?, cascade_count = ? WHERE id = ?",
        (datetime.now().isoformat(timespec="seconds"),
         _serialize_engine_result(result),
         int(result["cascade_count"]), disruption_id),
    )


async def _persist_engine_result(
    disruption_id: int, result: dict[str, Any],
    driver_id: int, disruption_type: str, context: dict[str, Any],
) -> None:
    """Run all four engine-output persistence steps (was main.py's helper)."""
    await _persist_disruption_mutations(driver_id, disruption_type, context)
    await _persist_schedule_changes(result)
    await _persist_loads_status(result)
    await _persist_disruption_log_update(disruption_id, result)


# ---------------------------------------------------------------------------
# Disruption description / context (shared with main.py pre-flight)
# ---------------------------------------------------------------------------

async def _disruption_context_from_log(disruption_id: int) -> dict[str, Any]:
    """Load context, description, driver_id, disruption_type, triggered_at."""
    row = await execute_query_one(
        "SELECT id, driver_id, disruption_type, description, context, "
        "triggered_at FROM disruption_log WHERE id = ?",
        (disruption_id,),
    )
    if row is None:
        raise RuntimeError(f"disruption_log row {disruption_id} not found")
    raw = dict(row)
    raw["context"] = json.loads(raw.get("context") or "{}")
    return raw


def _enrich_reassignments(
    reassignments: list[dict[str, Any]],
    driver_lookup: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach driver names so downstream agents can cite them."""
    out: list[dict[str, Any]] = []
    for r in reassignments:
        new_id = int(r.get("new_driver_id", 0))
        orig_id = int(r.get("original_driver_id", 0))
        out.append({
            **r,
            "original_driver_name": str(driver_lookup.get(orig_id, {}).get("name", "?")),
            "new_driver_name": str(driver_lookup.get(new_id, {}).get("name", "?")),
        })
    return out


def _engine_open_gaps_to_state(
    open_gaps: list[dict[str, Any]],
    drivers: list[dict[str, Any]],
    trucks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rename ``gap_duration_hours`` -> ``gap_hours`` and drop unfillable gaps.

    Gaps for drivers whose own status is not 'active' (sick / off_duty) or
    whose assigned truck is not 'operational' (breakdown / maintenance) are
    dropped here: there is no truck/driver capable of taking a new load, so
    feeding them to Load Scout would always produce ``no_viable_options``
    (the spec's hero scenario expects a happy-path recommendation when any
    other driver has a real gap).
    """
    drivers_by_id = {int(d["id"]): d for d in drivers}
    trucks_by_id = {int(t["id"]): t for t in trucks}
    out: list[dict[str, Any]] = []
    for g in open_gaps:
        driver = drivers_by_id.get(int(g.get("driver_id", -1)), {})
        if str(driver.get("status", "active")) != "active":
            continue
        truck = trucks_by_id.get(int(driver.get("truck_id", -1)), {})
        if str(truck.get("status", "operational")) != "operational":
            continue
        gap = dict(g)
        gap["gap_hours"] = float(gap.pop("gap_duration_hours", 0.0))
        out.append(gap)
    return out


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

@_with_trace(TraceComponent.ENGINE)
async def apply_disruption_node(state: DispatchState) -> DispatchState:
    """Snapshot original schedule, run the engine, persist, fill engine state."""
    disruption_id = int(state["disruption_id"])
    log_row = await _disruption_context_from_log(disruption_id)
    driver_id = int(log_row["driver_id"])
    disruption_type = str(log_row["disruption_type"])
    context = dict(log_row["context"])

    state["original_schedule"] = await _snapshot_original_schedule()
    inputs = await _load_engine_inputs()
    disruption_dict = {
        "driver_id": driver_id,
        "disruption_type": disruption_type,
        "context": context,
    }
    result = engine_module.reoptimize_schedule(
        disruption_dict,
        inputs["drivers"], inputs["trucks"], inputs["loads"], inputs["schedule"],
        inputs["carrier_settings"], inputs["market_conditions"],
        inputs["drive_times"], current_time=current_week_monday(),
    )
    await _persist_engine_result(
        disruption_id, result, driver_id, disruption_type, context,
    )

    # Re-fetch drivers/trucks AFTER persistence so the open-gaps filter sees
    # the post-mutation truck status (e.g. 'breakdown') and driver status
    # (e.g. 'sick') and can drop gaps for unfillable drivers.
    post_drivers = [dict(r) for r in await execute_query("SELECT * FROM drivers")]
    post_trucks = [dict(r) for r in await execute_query("SELECT * FROM trucks")]
    driver_lookup = {int(d["id"]): d for d in inputs["drivers"]}
    driver_row = driver_lookup.get(driver_id, {})
    state["disruption"] = {
        "driver_id": driver_id,
        "driver_name": str(driver_row.get("name", "Unknown")),
        "disruption_type": disruption_type,
        "description": str(log_row.get("description", "")),
        "context": context,
        "triggered_at": str(log_row.get("triggered_at", "")),
    }
    state["optimized_schedule"] = result["optimized_schedule"]
    state["reassignments"] = _enrich_reassignments(
        result["reassignments"], driver_lookup,
    )
    state["cascade_count"] = int(result["cascade_count"])
    state["constraint_report"] = [
        {"constraint_name": r.constraint_name,
         "passed": r.passed, "explanation": r.explanation}
        for r in result.get("constraint_report", [])
    ]
    state["solve_status"] = str(result["solve_status"])
    state["solve_time_ms"] = int(result["solve_time_ms"])
    state["open_gaps"] = _engine_open_gaps_to_state(
        result["open_gaps"], post_drivers, post_trucks,
    )
    state.setdefault("agents_run", []).append("engine")

    await _run_g4_on_engine_reassignments(state, inputs, post_drivers, post_trucks)
    return state


async def _run_g4_on_engine_reassignments(
    state: DispatchState,
    inputs: dict[str, Any],
    post_drivers: list[dict[str, Any]],
    post_trucks: list[dict[str, Any]],
) -> None:
    """Cascade Impact Check (G4) over each engine reassignment (observe-only).

    The engine has already chosen the receiving driver in the disruption
    cascade. G4 here doesn't change anything — it just records a guardrail
    row per reassignment so the dispatcher's "second opinion" panel shows
    whether the engine's pick has downstream conflicts on the receiving
    driver's existing schedule.
    """
    disruption_id = state.get("disruption_id") or None
    reassignments = state.get("reassignments") or []
    if not reassignments:
        return
    settings = inputs["carrier_settings"]
    schedule_with_loads = await _engine_schedule_with_loads()
    loads_by_id = {int(l["id"]): l for l in inputs["loads"]}
    now = current_week_monday()
    for r in reassignments:
        load_id = int(r.get("load_id", 0))
        load = loads_by_id.get(load_id)
        if not load:
            continue
        receiver_id = int(r.get("new_driver_id", 0))
        result = check_cascade_impact(
            receiver_id, load, settings, DRIVE_TIMES,
            post_drivers, post_trucks, schedule_with_loads, now,
        )
        state.setdefault("guardrail_results", []).append(dict(result))
        await _log_guardrail(
            "cascade_impact", result, disruption_id,
            extra_details={
                "phase": "engine_reassignment",
                "load_id": load_id,
                "new_driver_id": receiver_id,
            },
        )


async def _engine_schedule_with_loads() -> list[dict[str, Any]]:
    """Schedule rows joined with load fields for G4 cascade math."""
    rows = await execute_query(
        "SELECT s.id AS schedule_id, s.driver_id, s.load_id, s.status, "
        "s.assigned_at, s.completed_at, "
        "l.pickup_time, l.delivery_time, l.origin_city, l.origin_state, "
        "l.dest_city, l.dest_state, l.distance_miles "
        "FROM schedule s JOIN loads l ON l.id = s.load_id"
    )
    return [dict(r) for r in rows]


@_with_trace(TraceComponent.REPLANNING)
async def _replanning_node(state: DispatchState) -> DispatchState:
    """Wrap the imported replanning_node with tracing + agents_run tracking."""
    state = await replanning_node(state)
    state.setdefault("agents_run", []).append("replanning")
    return state


@_with_trace(TraceComponent.SUPERVISOR)
async def detect_gaps_node(state: DispatchState) -> DispatchState:
    """Passthrough; emits a routing decision trace to explain the next edge."""
    gap_count = len(state.get("open_gaps") or [])
    disruption_id = state.get("disruption_id") or None
    next_step = "market_intel" if gap_count > 0 else "finalize"
    await log_trace(
        TraceComponent.SUPERVISOR, TraceEventType.DECISION,
        f"detect_gaps -> {next_step}",
        disruption_id=disruption_id,
        details={"gap_count": gap_count, "next": next_step},
    )
    return state


@_with_trace(TraceComponent.MARKET_INTEL)
async def _market_intel_node(state: DispatchState) -> DispatchState:
    """Wrap the imported market_intel_node with tracing + agents_run tracking."""
    state = await market_intel_node(state)
    state.setdefault("agents_run", []).append("market_intel")
    return state


@_with_trace(TraceComponent.LOAD_SCOUT)
async def _load_scout_node(state: DispatchState) -> DispatchState:
    """Wrap the imported load_scout_node with agents_run tracking."""
    state = await load_scout_node(state)
    state.setdefault("agents_run", []).append("load_scout")
    return state


@_with_trace(TraceComponent.BROKER_OUTREACH)
async def _broker_outreach_node(state: DispatchState) -> DispatchState:
    """Wrap the imported broker_outreach_node with agents_run tracking."""
    state = await broker_outreach_node(state)
    if "broker_outreach" not in (state.get("agents_run") or []):
        state.setdefault("agents_run", []).append("broker_outreach")
    return state


@_with_trace(TraceComponent.GUARDRAIL)
async def _post_scoring_guardrails_node(state: DispatchState) -> DispatchState:
    """Run G2 (Profitability Floor) + G4 (Cascade Impact) on the selected load.

    G2 always runs (even when passing) so the trace shows the floor check
    happened. If G2 is below-floor, the recommendation is copied into
    ``selected_load['repositioning_recommendation']`` so the broker email
    + frontend can read it alongside the chosen load.

    G4 here is post-scoring (different from the engine-cascade G4 inside
    ``apply_disruption_node``): it asks whether the load_scout's pick would
    create downstream conflicts on the receiving driver's REMAINING schedule.
    """
    selected = state.get("selected_load") or {}
    if not selected or "load" not in selected:
        return state

    disruption_id = state.get("disruption_id") or None
    settings = await fetch_carrier_settings()
    market_lookup = await fetch_market_conditions_by_city()
    drivers = [dict(r) for r in await execute_query("SELECT * FROM drivers")]
    trucks = [dict(r) for r in await execute_query("SELECT * FROM trucks")]
    schedule_with_loads = await _engine_schedule_with_loads()

    gap = selected.get("gap") or {}
    g2 = check_profitability_floor(
        state.get("scored_loads") or [], settings, gap,
        DRIVE_TIMES, market_lookup,
    )
    state.setdefault("guardrail_results", []).append(dict(g2))
    await _log_guardrail("profitability_floor", g2, disruption_id)
    if g2.get("warning") and g2.get("repositioning_recommendation"):
        selected["repositioning_recommendation"] = (
            g2["repositioning_recommendation"]
        )
        state["selected_load"] = selected

    receiver_id = int(gap.get("driver_id", 0))
    g4 = check_cascade_impact(
        receiver_id, selected.get("load") or {}, settings, DRIVE_TIMES,
        drivers, trucks, schedule_with_loads, current_week_monday(),
    )
    state.setdefault("guardrail_results", []).append(dict(g4))
    await _log_guardrail(
        "cascade_impact", g4, disruption_id,
        extra_details={"phase": "post_scoring", "driver_id": receiver_id},
    )
    return state


@_with_trace(TraceComponent.SUPERVISOR)
async def await_approval_node(state: DispatchState) -> DispatchState:
    """Persist the full DispatchState and pause the flow at the HITL gate."""
    state["approval_status"] = "pending"
    disruption_id = int(state.get("disruption_id") or 0)
    await _persist_dispatch_state(disruption_id, state)
    await log_trace(
        TraceComponent.SUPERVISOR, TraceEventType.APPROVAL,
        "awaiting dispatcher approval",
        disruption_id=disruption_id,
        details={
            "selected_load_id": (
                state.get("selected_load", {}).get("load_board_id")
                if state.get("selected_load") else None
            ),
        },
    )
    return state


# ---------------------------------------------------------------------------
# Conditional edges
# ---------------------------------------------------------------------------

def _route_after_detect(state: DispatchState) -> str:
    """gaps -> market_intel; no gaps -> finalize."""
    return "market_intel" if (state.get("open_gaps") or []) else "finalize"


def _route_after_scout(state: DispatchState) -> str:
    """viable selected_load -> post_scoring_guardrails; otherwise -> finalize."""
    return (
        "post_scoring_guardrails" if state.get("selected_load") else "finalize"
    )


# ---------------------------------------------------------------------------
# State persistence (HITL)
# ---------------------------------------------------------------------------

async def _persist_dispatch_state(
    disruption_id: int, state: DispatchState,
) -> None:
    """Dump the full DispatchState to disruption_log.dispatch_state_json."""
    blob = json.dumps(dict(state), default=str)
    await execute_write(
        "UPDATE disruption_log SET dispatch_state_json = ? WHERE id = ?",
        (blob, disruption_id),
    )


async def load_dispatch_state(disruption_id: int) -> DispatchState | None:
    """Rehydrate a saved DispatchState from disruption_log; None if missing."""
    row = await execute_query_one(
        "SELECT dispatch_state_json FROM disruption_log WHERE id = ?",
        (disruption_id,),
    )
    if row is None or not row["dispatch_state_json"]:
        return None
    raw = json.loads(row["dispatch_state_json"])
    state = empty_state()
    state.update(raw)
    state["disruption_id"] = disruption_id
    return state


# ---------------------------------------------------------------------------
# Finalize node + booking writes + forward-roll
# ---------------------------------------------------------------------------

async def _book_load(
    selected: dict[str, Any], disruption_id: int,
) -> int | None:
    """Copy load_board entry to loads, insert schedule row, mark load_board booked."""
    load = selected.get("load") or {}
    gap = selected.get("gap") or {}
    driver_id = int(gap.get("driver_id") or 0)
    if not load or not driver_id:
        return None

    load_board_id = int(load.get("id") or selected.get("load_board_id") or 0)
    new_load_id = await execute_write(
        "INSERT INTO loads (load_type, origin_city, origin_state, dest_city, "
        "dest_state, pickup_time, delivery_time, rate, rate_per_mile, "
        "distance_miles, weight_lbs, equipment_required, broker_name, "
        "broker_email, estimated_dwell_hours, status) "
        "VALUES ('spot', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'assigned')",
        (
            str(load["origin_city"]), str(load["origin_state"]),
            str(load["dest_city"]), str(load["dest_state"]),
            str(load["pickup_time"]), str(load["delivery_time"]),
            float(load["rate"]), float(load["rate_per_mile"]),
            float(load["distance_miles"]), int(load["weight_lbs"]),
            str(load["equipment_required"]),
            str(load.get("broker_name", "")),
            str(load.get("broker_email", "")),
            float(load.get("estimated_dwell_hours", 0.0)),
        ),
    )
    await execute_write(
        "INSERT INTO schedule (driver_id, load_id, status, assigned_at, "
        "completed_at, original_driver_id, reassignment_reason) "
        "VALUES (?, ?, 'planned', ?, NULL, NULL, ?)",
        (driver_id, new_load_id,
         datetime.now().isoformat(timespec="seconds"),
         f"booked from load_board (disruption {disruption_id})"),
    )
    await execute_write(
        "UPDATE load_board SET status = 'booked' WHERE id = ?",
        (load_board_id,),
    )
    return new_load_id


def _route_hours(load: dict[str, Any]) -> float:
    """Loaded drive time origin->dest from drive_times; 0 if unmodeled."""
    dt = get_drive_time(
        str(load["origin_city"]), str(load["origin_state"]),
        str(load["dest_city"]), str(load["dest_state"]),
    )
    if not dt:
        return 0.0
    return float(dt["hours"])


async def _forward_roll_driver(
    selected: dict[str, Any],
) -> None:
    """Update driver location + HOS + miles after approving a load."""
    load = selected.get("load") or {}
    scoring = selected.get("scoring") or {}
    gap = selected.get("gap") or {}
    driver_id = int(gap.get("driver_id") or 0)
    if not driver_id or not load:
        return

    deadhead_h = float(scoring.get("deadhead_hours", 0.0))
    loaded_h = _route_hours(load)
    miles = float(load.get("distance_miles", 0.0)) + float(
        scoring.get("deadhead_miles", 0.0)
    )
    added_hours = min(deadhead_h + loaded_h, float(MAX_DRIVING_HOURS))
    await execute_write(
        "UPDATE drivers SET current_city = ?, current_state = ?, "
        "hos_hours_used = hos_hours_used + ?, "
        "weekly_miles_completed = weekly_miles_completed + ? "
        "WHERE id = ?",
        (str(load["dest_city"]), str(load["dest_state"]),
         added_hours, miles, driver_id),
    )


def _agents_to_log(state: DispatchState) -> list[str]:
    """Filter agents_run to only the four loggable agents (skip 'engine')."""
    valid = {"replanning", "market_intel", "load_scout", "broker_outreach"}
    return [a for a in (state.get("agents_run") or []) if a in valid]


def _agent_input_summary(name: str, state: DispatchState) -> str:
    """Short human-readable record of what the agent saw."""
    if name == "replanning":
        return (
            f"reassignments={len(state.get('reassignments') or [])}, "
            f"cascade={state.get('cascade_count', 0)}"
        )
    if name == "market_intel":
        return f"open_gaps={len(state.get('open_gaps') or [])}"
    if name == "load_scout":
        return f"scored_loads={len(state.get('scored_loads') or [])}"
    if name == "broker_outreach":
        sel = state.get("selected_load") or {}
        return f"selected_load_id={sel.get('load_board_id')}"
    return ""


def _agent_output_summary(name: str, state: DispatchState) -> str:
    """Short human-readable record of what the agent produced."""
    if name == "replanning":
        return (state.get("replanning_explanation") or "")[:280]
    if name == "market_intel":
        briefs = state.get("market_briefs") or {}
        return f"briefs={len(briefs)}"
    if name == "load_scout":
        sel = state.get("selected_load") or {}
        return f"selected_load_id={sel.get('load_board_id')}"
    if name == "broker_outreach":
        return (state.get("broker_email") or "")[:280]
    return ""


async def _insert_agent_decisions(
    state: DispatchState, dispatcher_action: str,
    override_load_id: int | None, override_reason: str | None,
    *, agent_recommended_load_id: int | None = None,
    agent_recommended_score: float | None = None,
) -> None:
    """INSERT one agent_decisions row per agent that actually ran in this flow.

    Decision-logging contract (Step 11 + Gap A2):

    * Iterates ``state['agents_run']`` filtered to the four loggable agents
      (``replanning``, ``market_intel``, ``load_scout``, ``broker_outreach``).
      The ``engine`` step is excluded because it is not an agent.
    * Happy approve/override path -> 4 rows.
    * No-viable-loads path -> 3 rows (broker_outreach skipped because
      ``selected_load`` was ``None`` and the supervisor routed past it).
    * No-gaps path -> 1 row (replanning only).
    * ``dispatcher_action`` is the same value for every row in this batch
      so the audit trail is uniform per disruption.
    * ``recommended_load_id`` and ``cycle_profit_score`` are set ONLY on the
      ``load_scout`` row — that is where the recommendation came from.
    * ``override_load_id`` and ``override_reason`` are set ONLY on the
      ``load_scout`` row, since it is the load_scout pick that was overridden.
    * ``quality_grade`` is the literal ``'pending'`` (Gap E) — Phase 4's
      grader will UPDATE these to real A/B/C/D/F letters.
    """
    disruption_id = int(state.get("disruption_id") or 0)
    selected = state.get("selected_load") or {}
    # ``recommended_load_id`` always reflects the AGENT'S original pick, even
    # when the dispatcher overrode it. On approve / reject paths
    # ``selected['load_board_id']`` is already the agent's pick. On override
    # the caller (`_finalize_approve`) snapshots the agent's pick BEFORE the
    # swap and passes it via ``agent_recommended_load_id`` so analyzers like
    # ``override_tracker`` can compare agent vs dispatcher cleanly.
    if agent_recommended_load_id is not None:
        rec_load_id: int | None = agent_recommended_load_id
    else:
        rec_load_id = selected.get("load_board_id")
    if agent_recommended_score is not None:
        score: float | None = agent_recommended_score
    else:
        score = (selected.get("scoring") or {}).get("final_score")
    now = datetime.now().isoformat(timespec="seconds")
    for name in _agents_to_log(state):
        rec_id = rec_load_id if name == "load_scout" else None
        s = score if name == "load_scout" else None
        ov_id = override_load_id if name == "load_scout" else None
        ov_reason = override_reason if name == "load_scout" else None
        await execute_write(
            "INSERT INTO agent_decisions (disruption_id, agent_name, "
            "input_summary, output_summary, recommended_load_id, "
            "cycle_profit_score, quality_grade, dispatcher_action, "
            "override_load_id, override_reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (disruption_id, name,
             _agent_input_summary(name, state),
             _agent_output_summary(name, state),
             rec_id, s, dispatcher_action, ov_id, ov_reason, now),
        )


async def _finalize_approve(
    state: DispatchState, action: str,
    override_details: dict[str, Any] | None,
) -> DispatchState:
    """Approve / override branch of finalize. Books the load + forward-rolls."""
    selected = state.get("selected_load") or {}
    disruption_id = int(state.get("disruption_id") or 0)
    # Snapshot the agent's pick BEFORE any override swap so the
    # ``recommended_load_id`` column on ``agent_decisions`` keeps the
    # original agent recommendation (analyzers compare it to
    # ``override_load_id``).
    agent_pick_id = (
        int(selected["load_board_id"])
        if selected and "load_board_id" in selected else None
    )
    agent_pick_score = (
        float((selected.get("scoring") or {}).get("final_score", 0.0))
        if selected else None
    )
    if action == "override" and override_details:
        state["override_details"] = override_details
        load_board_id = int(override_details.get("load_board_id") or 0)
        await _replace_selected_with_override(state, load_board_id)
        selected = state.get("selected_load") or {}

    if selected:
        await _book_load(selected, disruption_id)
        await _forward_roll_driver(selected)

    override_load_id = (
        int(override_details["load_board_id"])
        if action == "override" and override_details else None
    )
    override_reason = (
        str(override_details.get("reason", ""))
        if action == "override" and override_details else None
    )
    await _insert_agent_decisions(
        state,
        dispatcher_action=action,
        override_load_id=override_load_id,
        override_reason=override_reason,
        agent_recommended_load_id=agent_pick_id,
        agent_recommended_score=agent_pick_score,
    )

    if action == "override" and override_details:
        await _record_override_comparison(
            state, override_details,
            agent_recommended_load_id=agent_pick_id,
            agent_recommended_score=agent_pick_score,
        )
    await _grade_and_update(state, disruption_id, action=action)
    state["approval_status"] = action
    return state


async def _record_override_comparison(
    state: DispatchState, override_details: dict[str, Any],
    *, agent_recommended_load_id: int | None,
    agent_recommended_score: float | None,
) -> None:
    """Re-score the dispatcher's override and persist the comparison.

    The agent's original pick is captured by the caller BEFORE the override
    swap, so we always have the right ``recommended_load_id`` regardless of
    state mutations.
    """
    disruption_id = int(state.get("disruption_id") or 0)
    if disruption_id <= 0:
        return
    agent_load_id = agent_recommended_load_id
    agent_score = agent_recommended_score
    chosen_load_id = int(override_details.get("load_board_id") or 0)
    if chosen_load_id <= 0:
        return
    reason = str(override_details.get("reason", "") or "")
    try:
        await log_override(
            disruption_id=disruption_id,
            agent_recommended_load_id=agent_load_id,
            agent_recommended_score=agent_score,
            dispatcher_chosen_load_id=chosen_load_id,
            dispatcher_reason=reason,
        )
    except Exception as exc:  # noqa: BLE001 — never block finalize on RLHF logging.
        log.warning("override_tracker.log_override failed: %s", exc)


async def _grade_and_update(
    state: DispatchState, disruption_id: int, *, action: str,
) -> str:
    """Grade ``state['selected_load']`` and UPDATE the agent_decisions row.

    Emits a SUPERVISOR DECISION trace per plan Step 11. Returns the grade
    letter so callers can include it in their own log lines if needed.
    """
    selected = state.get("selected_load")
    scored = list(state.get("scored_loads") or [])
    guardrails = list(state.get("guardrail_results") or [])
    gap = (selected or {}).get("gap") if isinstance(selected, dict) else None
    grade_payload = grade_decision(
        selected if isinstance(selected, dict) else None,
        scored, guardrails, gap,
    )
    grade = str(grade_payload.get("grade", "C"))
    notes = str(grade_payload.get("improvement_notes", ""))
    if disruption_id > 0:
        await execute_write(
            "UPDATE agent_decisions SET quality_grade = ? "
            "WHERE disruption_id = ? AND agent_name = 'load_scout'",
            (grade, disruption_id),
        )
    state.setdefault("decision_quality", {})[action] = grade_payload
    await log_trace(
        component=TraceComponent.SUPERVISOR,
        event_type=TraceEventType.DECISION,
        message=f"Decision graded: {grade} - {notes}",
        disruption_id=disruption_id if disruption_id > 0 else None,
        details={
            "grade": grade,
            "score_gap": grade_payload.get("score_gap"),
            "factors_considered": grade_payload.get("factors_considered"),
            "reasoning_quality": grade_payload.get("reasoning_quality"),
            "action": action,
        },
    )
    state["trace_log"] = list(get_current_trace())
    return grade


async def _replace_selected_with_override(
    state: DispatchState, load_board_id: int,
) -> None:
    """Swap state.selected_load to the dispatcher's chosen load_board entry."""
    from backend.agents._data import load_board_as_load

    row = await execute_query_one(
        "SELECT * FROM load_board WHERE id = ?", (load_board_id,),
    )
    if row is None:
        return
    load = load_board_as_load(dict(row))
    gap = (state.get("selected_load") or {}).get("gap") or {}
    if not gap:
        gaps = state.get("open_gaps") or []
        if gaps:
            gap = gaps[0]
    state["selected_load"] = {
        "load_board_id": load_board_id,
        "load": load,
        "scoring": {"final_score": 0.0, "deadhead_hours": 0.0,
                    "deadhead_miles": 0.0},
        "constraint_report": [],
        "reasoning": "Dispatcher override — engine scoring bypassed.",
        "gap": gap,
    }


async def _finalize_no_viable(state: DispatchState) -> DispatchState:
    """Path entered when load_scout returned selected_load=None."""
    state["selected_load"] = {
        "recommendation": "no viable options - recommend repositioning to "
                          "nearest high-capacity market",
    }
    state["approval_status"] = "no_viable_options"
    await _insert_agent_decisions(
        state, dispatcher_action="pending",
        override_load_id=None, override_reason=None,
    )
    return state


async def _finalize_no_gaps(state: DispatchState) -> DispatchState:
    """Path entered when detect_gaps saw open_gaps == []."""
    state["approval_status"] = "no_action_needed"
    await _insert_agent_decisions(
        state, dispatcher_action="pending",
        override_load_id=None, override_reason=None,
    )
    return state


@_with_trace(TraceComponent.SUPERVISOR)
async def finalize_node(state: DispatchState) -> DispatchState:
    """Branch by entry path. Three terminal shapes per Gap A2."""
    open_gaps = state.get("open_gaps") or []
    selected = state.get("selected_load") or {}
    if not open_gaps:
        return await _finalize_no_gaps(state)
    if not selected or "load" not in selected:
        return await _finalize_no_viable(state)
    return await _finalize_approve(state, "approved", None)


# ---------------------------------------------------------------------------
# LangGraph wiring
# ---------------------------------------------------------------------------

def build_graph():
    """Compile the supervisor StateGraph used by ``run_disruption_flow``.

    Phase 4 inserts ``post_scoring_guardrails`` between ``load_scout`` and
    ``broker_outreach`` so G2 (Profitability Floor) and G4 (Cascade Impact)
    run on the selected load before the broker outreach generates an email.
    The no-viable-load short-circuit keeps routing straight to ``finalize``.
    """
    g = StateGraph(DispatchState)
    g.add_node("apply_disruption", apply_disruption_node)
    g.add_node("replanning", _replanning_node)
    g.add_node("detect_gaps", detect_gaps_node)
    g.add_node("market_intel", _market_intel_node)
    g.add_node("load_scout", _load_scout_node)
    g.add_node("post_scoring_guardrails", _post_scoring_guardrails_node)
    g.add_node("broker_outreach", _broker_outreach_node)
    g.add_node("await_approval", await_approval_node)
    g.add_node("finalize", finalize_node)

    g.set_entry_point("apply_disruption")
    g.add_edge("apply_disruption", "replanning")
    g.add_edge("replanning", "detect_gaps")
    g.add_conditional_edges(
        "detect_gaps", _route_after_detect,
        {"market_intel": "market_intel", "finalize": "finalize"},
    )
    g.add_edge("market_intel", "load_scout")
    g.add_conditional_edges(
        "load_scout", _route_after_scout,
        {
            "post_scoring_guardrails": "post_scoring_guardrails",
            "finalize": "finalize",
        },
    )
    g.add_edge("post_scoring_guardrails", "broker_outreach")
    g.add_edge("broker_outreach", "await_approval")
    g.add_edge("await_approval", END)
    g.add_edge("finalize", END)
    return g.compile()


graph = build_graph()


# ---------------------------------------------------------------------------
# Public top-level helpers
# ---------------------------------------------------------------------------

async def run_disruption_flow(
    payload: DisruptionRequest, disruption_id: int,
) -> DispatchState:
    """Run the full pipeline up to await_approval. Returns the persisted state.

    The endpoint owns disruption_log INSERT and tracer.start_flow before
    calling us; we simply run the graph with disruption_id pre-populated.
    """
    state = empty_state()
    state["disruption_id"] = disruption_id
    try:
        result = await graph.ainvoke(state)
    finally:
        end_flow()
    final_state = empty_state()
    final_state.update(result)
    return final_state


def _next_unrejected(scored: list[dict[str, Any]], rejected: set[int]) -> dict[str, Any] | None:
    """Pick the next entry whose load_board_id is not in rejected."""
    for entry in scored:
        if int(entry.get("load_board_id", 0)) not in rejected:
            return entry
    return None


async def _pick_next_and_outreach(state: DispatchState) -> DispatchState:
    """Drop rejected, swap selected_load, re-run broker_outreach + persist."""
    rejected = set(state.get("rejected_load_ids") or [])
    scored = [
        s for s in (state.get("scored_loads") or [])
        if int(s.get("load_board_id", 0)) not in rejected
    ]
    state["scored_loads"] = scored
    nxt = _next_unrejected(scored, rejected)
    if nxt is None:
        last_selected = state.get("selected_load")
        state["approval_status"] = "exhausted"
        disruption_id = int(state.get("disruption_id") or 0)
        if isinstance(last_selected, dict):
            state["selected_load"] = last_selected
            await _insert_agent_decisions(
                state, dispatcher_action="reject",
                override_load_id=None, override_reason=None,
            )
            await _grade_and_update(state, disruption_id, action="reject")
        state["selected_load"] = None
        await _persist_dispatch_state(disruption_id, state)
        return state

    gap = (state.get("selected_load") or {}).get("gap") or {}
    if not gap:
        gaps = state.get("open_gaps") or []
        gap = gaps[0] if gaps else {}
    state["selected_load"] = {
        "load_board_id": nxt["load_board_id"],
        "load": nxt["load"],
        "scoring": nxt["scoring"],
        "constraint_report": nxt.get("constraint_report", []),
        "reasoning": "Selected after dispatcher rejection of prior recommendation.",
        "gap": gap,
    }
    state = await _broker_outreach_node(state)
    state = await await_approval_node(state)
    return state


async def handle_approval(
    disruption_id: int, action: str,
    override_details: dict[str, Any] | None = None,
) -> DispatchState:
    """Resume the flow from saved state. Action in {approve, reject, override}."""
    state = await load_dispatch_state(disruption_id)
    if state is None:
        raise RuntimeError(
            f"No saved DispatchState for disruption {disruption_id}"
        )
    start_flow(disruption_id)
    state["trace_log"] = await _seed_trace_buffer(disruption_id)
    try:
        if action == "approve":
            state = await _finalize_approve(state, "approved", None)
        elif action == "override":
            state = await _finalize_approve(state, "override", override_details)
        elif action == "reject":
            rejected_id = (
                state.get("selected_load") or {}
            ).get("load_board_id")
            if rejected_id is not None:
                state.setdefault("rejected_load_ids", []).append(int(rejected_id))
            state = await _pick_next_and_outreach(state)
        else:
            raise ValueError(f"unknown action {action!r}")
    finally:
        end_flow()
    await _persist_dispatch_state(disruption_id, state)
    state["trace_log"] = list(get_current_trace())
    return state


async def _seed_trace_buffer(disruption_id: int) -> list[dict[str, Any]]:
    """Pre-load the in-memory trace buffer with rows from this disruption."""
    rows = await execute_query(
        "SELECT id, disruption_id, timestamp, component, event_type, "
        "message, details_json, duration_ms FROM trace_log "
        "WHERE disruption_id = ? ORDER BY id",
        (disruption_id,),
    )
    return [dict(r) for r in rows]
