"""FastAPI application: lifespan startup, CORS, and all Phase 1 endpoints.

Every successful response is wrapped in :class:`SuccessSingle` or
:class:`SuccessList` per the .cursorrules API contract. ``/api/v1/health`` is
the documented exception and returns its own flat shape.

On startup the lifespan handler creates the schema and runs the idempotent
seed loaders so the demo is "clone, install, run, ready" with zero manual DB
steps. Logging is configured as single-line JSON so traces are grep-friendly.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from logging.config import dictConfig
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.config import API_PREFIX
from backend.database import (
    execute_query,
    execute_query_one,
    execute_write,
    init_db,
)
from backend.drive_times import DRIVE_TIMES, get_drive_time
from backend.models import (
    AgentDecisionResponse,
    AgentDecisionRowResponse,
    CarrierSettingsResponse,
    CarrierSettingsUpdate,
    ConstraintCheckResult,
    DisruptionRequest,
    DisruptionResponse,
    DisruptionResultResponse,
    DisruptionType,
    DriverResponse,
    DriveTimeResponse,
    EquipmentType,
    FeasibleLoadResponse,
    HealthResponse,
    LoadBoardResponse,
    LoadResponse,
    LoadStatus,
    MarketBriefResponse,
    MarketConditionResponse,
    OpenGapResponse,
    OverrideRequest,
    Pagination,
    ProactiveAlertResponse,
    ReassignmentEntry,
    ScheduleResponse,
    ScheduleSlot,
    ScoreLoadResponse,
    ScoredLoadResponse,
    ScoringBreakdown,
    SelectedLoadResponse,
    SuccessList,
    SuccessSingle,
    TraceComponent,
    TraceEventType,
    TraceLogResponse,
    TruckResponse,
    UnassignedLoadResponse,
    WeeklyDriverEntry,
    WeeklyScheduleResponse,
)
from backend.optimizer import engine as engine_module
from backend.optimizer.constraints import (
    ConstraintResult,
    check_all_hard_constraints,
)
from backend.optimizer.scoring import score_load
from backend.seed import current_week_monday, seed_all
from backend.tracer.trace_logger import log_trace, start_flow as tracer_start_flow
from backend.agents import schedule_monitor as schedule_monitor_module
from backend.agents import supervisor as supervisor_module
from backend.evals import override_tracker as override_tracker_module
from backend.evals import scenarios as scenarios_module


class JsonFormatter(logging.Formatter):
    """Render log records as compact single-line JSON for grep / log shippers."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


LOGGING_CONFIG: dict[str, object] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": JsonFormatter}},
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "json"}
    },
    "root": {"level": "INFO", "handlers": ["console"]},
}


log = logging.getLogger("backend.main")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Init DB schema and run idempotent seeds on startup; quiet shutdown."""
    dictConfig(LOGGING_CONFIG)
    log.info("startup: initializing database")
    await init_db()
    log.info("startup: running idempotent seed loaders")
    await seed_all()
    log.info("startup: complete")
    yield
    log.info("shutdown: complete")


app = FastAPI(
    title="TrueMile Dispatch Intelligence Demo",
    description="Phase 1: foundation and data layer.",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS allow_origins=["*"] is for the demo only — restrict to the dashboard
# origin in production (e.g. ["https://dashboard.truemile.ai"]).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Phase 5 — Frontend serving
# ---------------------------------------------------------------------------
# The single-page React app lives in /frontend (index.html + app.jsx). We mount
# /static so the browser can fetch app.jsx, and / returns index.html which
# bootstraps React via Babel Standalone + Tailwind CDN per the spec.

_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if _FRONTEND_DIR.is_dir():
    app.mount(
        "/static",
        StaticFiles(directory=str(_FRONTEND_DIR)),
        name="static",
    )


@app.get("/", include_in_schema=False)
async def serve_dashboard() -> FileResponse:
    """Return the dashboard HTML shell so http://localhost:8000 loads the app."""
    index_path = _FRONTEND_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="frontend/index.html not found")
    return FileResponse(str(index_path))


def _paginate_all(items: Sequence[object]) -> Pagination:
    """Build a Pagination wrapper for endpoints that return everything in one shot.

    Phase 1 endpoints don't paginate yet, but the response contract requires
    the field so downstream phases can add real paging without breaking
    consumers. ``limit == total == len(items)`` and ``offset == 0``.
    """
    return Pagination(limit=len(items), offset=0, total=len(items))


async def _load_map_by_ids(load_ids: list[int]) -> dict[int, LoadResponse]:
    """Fetch loads matching ``load_ids`` and return a ``{id: LoadResponse}`` map."""
    if not load_ids:
        return {}
    placeholders = ",".join(["?"] * len(load_ids))
    rows = await execute_query(
        f"SELECT * FROM loads WHERE id IN ({placeholders})", load_ids
    )
    return {row["id"]: LoadResponse(**dict(row)) for row in rows}


def _build_slots(
    schedule_rows: Sequence[object], loads_by_id: dict[int, LoadResponse]
) -> list[ScheduleSlot]:
    """Materialize ScheduleSlot objects sorted chronologically by pickup_time."""
    slots = [
        ScheduleSlot(
            id=row["id"],
            status=row["status"],
            assigned_at=row["assigned_at"],
            completed_at=row["completed_at"],
            original_driver_id=row["original_driver_id"],
            reassignment_reason=row["reassignment_reason"],
            load=loads_by_id[row["load_id"]],
        )
        for row in schedule_rows
    ]
    slots.sort(key=lambda s: s.load.pickup_time)
    return slots


@app.get("/api/v1/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Health probe: confirm DB is reachable and report table count.

    Returns a flat shape (not the standard ``{"data": ...}`` wrapper) because
    health probes are conventionally minimal and consumed by load balancers.
    """
    rows = await execute_query(
        "SELECT COUNT(*) AS c FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    table_count = int(rows[0]["c"]) if rows else 0
    return HealthResponse(status="ok", database="connected", tables=table_count)


@app.get(f"{API_PREFIX}/drivers", response_model=SuccessList[DriverResponse])
async def list_drivers() -> SuccessList[DriverResponse]:
    """Return all drivers in id order with their hours and home info."""
    rows = await execute_query("SELECT * FROM drivers ORDER BY id")
    items = [DriverResponse(**dict(r)) for r in rows]
    return SuccessList[DriverResponse](data=items, pagination=_paginate_all(items))


@app.get(f"{API_PREFIX}/drivers/{{driver_id}}", response_model=SuccessSingle[DriverResponse])
async def get_driver(driver_id: int) -> SuccessSingle[DriverResponse]:
    """Fetch a single driver by id; 404 if not found."""
    row = await execute_query_one("SELECT * FROM drivers WHERE id = ?", (driver_id,))
    if row is None:
        raise HTTPException(status_code=404, detail=f"Driver {driver_id} not found")
    return SuccessSingle[DriverResponse](data=DriverResponse(**dict(row)))


@app.get(f"{API_PREFIX}/trucks", response_model=SuccessList[TruckResponse])
async def list_trucks() -> SuccessList[TruckResponse]:
    """Return all trucks in id order with equipment type and current driver."""
    rows = await execute_query("SELECT * FROM trucks ORDER BY id")
    items = [TruckResponse(**dict(r)) for r in rows]
    return SuccessList[TruckResponse](data=items, pagination=_paginate_all(items))


@app.get(f"{API_PREFIX}/trucks/{{truck_id}}", response_model=SuccessSingle[TruckResponse])
async def get_truck(truck_id: int) -> SuccessSingle[TruckResponse]:
    """Fetch a single truck by id; 404 if not found."""
    row = await execute_query_one("SELECT * FROM trucks WHERE id = ?", (truck_id,))
    if row is None:
        raise HTTPException(status_code=404, detail=f"Truck {truck_id} not found")
    return SuccessSingle[TruckResponse](data=TruckResponse(**dict(row)))


@app.get(f"{API_PREFIX}/loads", response_model=SuccessList[LoadResponse])
async def list_loads(
    status: LoadStatus | None = Query(default=None),
) -> SuccessList[LoadResponse]:
    """List loads, optionally filtered by ``status`` (assigned / unassigned / etc.)."""
    sql = "SELECT * FROM loads"
    params: tuple[object, ...] = ()
    if status is not None:
        sql += " WHERE status = ?"
        params = (status.value,)
    sql += " ORDER BY pickup_time"
    rows = await execute_query(sql, params)
    items = [LoadResponse(**dict(r)) for r in rows]
    return SuccessList[LoadResponse](data=items, pagination=_paginate_all(items))


@app.get(f"{API_PREFIX}/loads/{{load_id}}", response_model=SuccessSingle[LoadResponse])
async def get_load(load_id: int) -> SuccessSingle[LoadResponse]:
    """Fetch a single load by id; 404 if not found."""
    row = await execute_query_one("SELECT * FROM loads WHERE id = ?", (load_id,))
    if row is None:
        raise HTTPException(status_code=404, detail=f"Load {load_id} not found")
    return SuccessSingle[LoadResponse](data=LoadResponse(**dict(row)))


@app.get(f"{API_PREFIX}/schedule", response_model=SuccessSingle[WeeklyScheduleResponse])
async def get_weekly_schedule() -> SuccessSingle[WeeklyScheduleResponse]:
    """Return every driver and their loads, grouped + chronological per driver.

    Drivers with no schedule rows still appear with an empty ``schedule`` list
    so the dashboard renders all 8 drivers (including Chen, who has no loads).
    """
    drivers_rows = await execute_query("SELECT * FROM drivers ORDER BY id")
    schedule_rows = await execute_query("SELECT * FROM schedule ORDER BY driver_id")
    loads_by_id = await _load_map_by_ids(
        list({r["load_id"] for r in schedule_rows})
    )
    grouped: dict[int, list[ScheduleSlot]] = {}
    for s in schedule_rows:
        grouped.setdefault(s["driver_id"], []).append(
            ScheduleSlot(
                id=s["id"], status=s["status"], assigned_at=s["assigned_at"],
                completed_at=s["completed_at"],
                original_driver_id=s["original_driver_id"],
                reassignment_reason=s["reassignment_reason"],
                load=loads_by_id[s["load_id"]],
            )
        )
    for slots in grouped.values():
        slots.sort(key=lambda x: x.load.pickup_time)
    entries = [
        WeeklyDriverEntry(
            driver=DriverResponse(**dict(d)), schedule=grouped.get(d["id"], [])
        )
        for d in drivers_rows
    ]
    return SuccessSingle[WeeklyScheduleResponse](
        data=WeeklyScheduleResponse(drivers=entries)
    )


@app.get(
    f"{API_PREFIX}/schedule/driver/{{driver_id}}",
    response_model=SuccessSingle[WeeklyDriverEntry],
)
async def get_driver_schedule(driver_id: int) -> SuccessSingle[WeeklyDriverEntry]:
    """Schedule for a single driver. 404 if the driver doesn't exist."""
    driver_row = await execute_query_one(
        "SELECT * FROM drivers WHERE id = ?", (driver_id,)
    )
    if driver_row is None:
        raise HTTPException(status_code=404, detail=f"Driver {driver_id} not found")
    sched_rows = await execute_query(
        "SELECT * FROM schedule WHERE driver_id = ?", (driver_id,)
    )
    loads_by_id = await _load_map_by_ids([r["load_id"] for r in sched_rows])
    slots = _build_slots(sched_rows, loads_by_id)
    return SuccessSingle[WeeklyDriverEntry](
        data=WeeklyDriverEntry(driver=DriverResponse(**dict(driver_row)), schedule=slots)
    )


@app.get(f"{API_PREFIX}/load-board", response_model=SuccessList[LoadBoardResponse])
async def list_load_board(
    equipment_type: EquipmentType | None = Query(default=None),
    origin_city: str | None = Query(default=None),
    origin_state: str | None = Query(default=None),
    max_deadhead_miles: float | None = Query(default=None, ge=0),
) -> SuccessList[LoadBoardResponse]:
    """Available load_board entries with optional filtering.

    ``max_deadhead_miles`` is computed as the drive-time distance from the
    user-supplied (``origin_city``, ``origin_state``) to each entry's origin
    city; entries without a modeled drive route are excluded when the filter
    is active.
    """
    sql = "SELECT * FROM load_board WHERE status = 'available'"
    params: list[object] = []
    if equipment_type is not None:
        sql += " AND equipment_required = ?"
        params.append(equipment_type.value)
    if origin_city is not None:
        sql += " AND origin_city = ?"
        params.append(origin_city)
    sql += " ORDER BY pickup_window_start"
    rows = await execute_query(sql, tuple(params))
    items = [LoadBoardResponse(**dict(r)) for r in rows]
    if max_deadhead_miles is not None and origin_city and origin_state:
        items = [
            i for i in items
            if (dt := get_drive_time(origin_city, origin_state, i.origin_city, i.origin_state))
            and dt["miles"] <= max_deadhead_miles
        ]
    return SuccessList[LoadBoardResponse](data=items, pagination=_paginate_all(items))


@app.get(
    f"{API_PREFIX}/load-board/{{entry_id}}",
    response_model=SuccessSingle[LoadBoardResponse],
)
async def get_load_board_entry(entry_id: int) -> SuccessSingle[LoadBoardResponse]:
    """Fetch a single load_board entry by id; 404 if not found."""
    row = await execute_query_one(
        "SELECT * FROM load_board WHERE id = ?", (entry_id,)
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Load board entry {entry_id} not found"
        )
    return SuccessSingle[LoadBoardResponse](data=LoadBoardResponse(**dict(row)))


@app.get(
    f"{API_PREFIX}/market-conditions",
    response_model=SuccessList[MarketConditionResponse],
)
async def list_market_conditions() -> SuccessList[MarketConditionResponse]:
    """Return all 24 city market_conditions rows, ordered by capacity descending."""
    rows = await execute_query(
        "SELECT * FROM market_conditions ORDER BY capacity_score DESC, city ASC"
    )
    items = [MarketConditionResponse(**dict(r)) for r in rows]
    return SuccessList[MarketConditionResponse](
        data=items, pagination=_paginate_all(items)
    )


@app.get(
    f"{API_PREFIX}/market-conditions/{{city}}",
    response_model=SuccessSingle[MarketConditionResponse],
)
async def get_market_condition(city: str) -> SuccessSingle[MarketConditionResponse]:
    """Fetch market_conditions for a city by name; 404 if not seeded."""
    row = await execute_query_one(
        "SELECT * FROM market_conditions WHERE city = ?", (city,)
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"No market conditions found for city '{city}'"
        )
    return SuccessSingle[MarketConditionResponse](
        data=MarketConditionResponse(**dict(row))
    )


@app.get(
    f"{API_PREFIX}/carrier-settings",
    response_model=SuccessSingle[CarrierSettingsResponse],
)
async def get_carrier_settings() -> SuccessSingle[CarrierSettingsResponse]:
    """Return the single carrier_settings row (id always 1 in this demo)."""
    row = await execute_query_one("SELECT * FROM carrier_settings WHERE id = 1")
    if row is None:
        raise HTTPException(status_code=500, detail="carrier_settings missing")
    return SuccessSingle[CarrierSettingsResponse](
        data=CarrierSettingsResponse(**dict(row))
    )


@app.patch(
    f"{API_PREFIX}/carrier-settings",
    response_model=SuccessSingle[CarrierSettingsResponse],
)
async def update_carrier_settings(
    payload: CarrierSettingsUpdate,
) -> SuccessSingle[CarrierSettingsResponse]:
    """Apply a partial update and return the refreshed row.

    Empty bodies are rejected with 400 so callers can't silently no-op.
    """
    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No updatable fields provided")
    set_clause = ", ".join(f"{column} = ?" for column in updates)
    values = list(updates.values()) + [1]
    await execute_write(
        f"UPDATE carrier_settings SET {set_clause} WHERE id = ?", values
    )
    row = await execute_query_one("SELECT * FROM carrier_settings WHERE id = 1")
    return SuccessSingle[CarrierSettingsResponse](
        data=CarrierSettingsResponse(**dict(row))  # type: ignore[arg-type]
    )


@app.get(f"{API_PREFIX}/disruptions", response_model=SuccessList[DisruptionResponse])
async def list_disruptions() -> SuccessList[DisruptionResponse]:
    """List disruption_log entries; empty in Phase 1 until disruptions trigger."""
    rows = await execute_query("SELECT * FROM disruption_log ORDER BY triggered_at DESC")
    items = [DisruptionResponse(**dict(r)) for r in rows]
    return SuccessList[DisruptionResponse](
        data=items, pagination=_paginate_all(items)
    )


@app.get(
    f"{API_PREFIX}/decisions",
    response_model=SuccessList[AgentDecisionRowResponse],
)
async def list_agent_decisions(
    limit: int = Query(default=50, ge=1, le=500),
) -> SuccessList[AgentDecisionRowResponse]:
    """Recent agent_decisions joined with disruption_log (Phase 5 Recent Decisions).

    The Evaluations dashboard renders timestamp / disruption type / recommended
    load / quality grade per row, which requires both tables. Returning a
    flattened row dodges the N+1 fetch the Phase 5 plan called out (Gap 1).
    Defaults to the 50 most recent rows, configurable via ``?limit=N``.
    """
    rows = await execute_query(
        "SELECT ad.id AS id, "
        "       ad.disruption_id AS disruption_id, "
        "       dl.disruption_type AS disruption_type, "
        "       ad.agent_name AS agent_name, "
        "       ad.recommended_load_id AS recommended_load_id, "
        "       ad.override_load_id AS override_load_id, "
        "       ad.quality_grade AS quality_grade, "
        "       ad.dispatcher_action AS dispatcher_action, "
        "       ad.created_at AS created_at "
        "FROM agent_decisions ad "
        "LEFT JOIN disruption_log dl ON dl.id = ad.disruption_id "
        "ORDER BY ad.created_at DESC "
        "LIMIT ?",
        (limit,),
    )
    items = [AgentDecisionRowResponse(**dict(r)) for r in rows]
    return SuccessList[AgentDecisionRowResponse](
        data=items, pagination=_paginate_all(items)
    )


@app.get(f"{API_PREFIX}/trace-log", response_model=SuccessList[TraceLogResponse])
async def list_trace_log(
    disruption_id: int | None = Query(default=None),
    component: TraceComponent | None = Query(default=None),
) -> SuccessList[TraceLogResponse]:
    """Trace events with optional filters; empty in Phase 1 (populated in Phase 3)."""
    sql = "SELECT * FROM trace_log"
    params: list[object] = []
    conditions: list[str] = []
    if disruption_id is not None:
        conditions.append("disruption_id = ?")
        params.append(disruption_id)
    if component is not None:
        conditions.append("component = ?")
        params.append(component.value)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY timestamp"
    rows = await execute_query(sql, tuple(params))
    items = [TraceLogResponse(**dict(r)) for r in rows]
    return SuccessList[TraceLogResponse](
        data=items, pagination=_paginate_all(items)
    )


@app.get(
    f"{API_PREFIX}/drive-time/{{origin_city}}/{{origin_state}}/{{dest_city}}/{{dest_state}}",
    response_model=SuccessSingle[DriveTimeResponse],
)
async def lookup_drive_time(
    origin_city: str,
    origin_state: str,
    dest_city: str,
    dest_state: str,
) -> SuccessSingle[DriveTimeResponse]:
    """Drive-time lookup; 404 if the (origin, dest) pair isn't in the matrix."""
    entry = get_drive_time(origin_city, origin_state, dest_city, dest_state)
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No drive time entry for {origin_city}, {origin_state} -> "
                f"{dest_city}, {dest_state}"
            ),
        )
    return SuccessSingle[DriveTimeResponse](
        data=DriveTimeResponse(
            origin_city=origin_city, origin_state=origin_state,
            dest_city=dest_city, dest_state=dest_state,
            hours=entry["hours"], miles=entry["miles"],
        )
    )


def _enrich_schedule_rows(
    rows: Sequence[dict[str, Any]],
    drivers_lookup: dict[int, DriverResponse],
    loads_lookup: dict[int, LoadResponse],
) -> list[ScheduleResponse]:
    """Hydrate engine output rows into ``ScheduleResponse`` objects.

    The engine emits lightweight dicts (driver_id, load_id, status, ...);
    this helper joins them with full driver and load resources so the API
    response is self-describing per the .cursorrules contract.
    """
    out: list[ScheduleResponse] = []
    for row in rows:
        driver_id = int(row["driver_id"])
        load_id = int(row["load_id"])
        if driver_id not in drivers_lookup or load_id not in loads_lookup:
            continue
        out.append(ScheduleResponse(
            id=int(row["id"]) if row.get("id") is not None else 0,
            status=str(row["status"]),
            assigned_at=row["assigned_at"],
            completed_at=row.get("completed_at"),
            original_driver_id=row.get("original_driver_id"),
            reassignment_reason=row.get("reassignment_reason"),
            driver=drivers_lookup[driver_id],
            load=loads_lookup[load_id],
        ))
    return out


async def _load_engine_inputs() -> dict[str, Any]:
    """Fetch the six DB inputs the engine consumes plus drive_times."""
    drivers = [dict(r) for r in await execute_query("SELECT * FROM drivers")]
    trucks = [dict(r) for r in await execute_query("SELECT * FROM trucks")]
    loads = [dict(r) for r in await execute_query(
        "SELECT * FROM loads WHERE status IN ('assigned', 'unassigned')"
    )]
    schedule = [dict(r) for r in await execute_query("SELECT * FROM schedule")]
    cs_row = await execute_query_one("SELECT * FROM carrier_settings WHERE id = 1")
    if cs_row is None:
        raise HTTPException(status_code=500, detail="carrier_settings missing")
    market = [dict(r) for r in await execute_query("SELECT * FROM market_conditions")]
    return {
        "drivers": drivers, "trucks": trucks, "loads": loads,
        "schedule": schedule, "carrier_settings": dict(cs_row),
        "market_conditions": market, "drive_times": DRIVE_TIMES,
    }


def _validate_disruption_payload(
    payload: DisruptionRequest, driver_row: dict[str, Any], loads: list[dict[str, Any]],
    schedule: list[dict[str, Any]],
) -> dict[str, Any]:
    """Per-type context validation; raises 422 with a clear detail on failure."""
    context = dict(payload.context or {})
    if payload.disruption_type == DisruptionType.HOME_TIME_CHANGE:
        new_deadline = context.get("new_deadline")
        if not isinstance(new_deadline, str):
            raise HTTPException(
                status_code=422,
                detail="home_time_change requires context.new_deadline (ISO-8601 string)",
            )
        try:
            datetime.fromisoformat(new_deadline)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=f"context.new_deadline is not parseable as ISO-8601: {new_deadline!r}",
            )
    elif payload.disruption_type == DisruptionType.PICKUP_RESCHEDULE:
        load_id = context.get("load_id")
        new_pickup = context.get("new_pickup_time")
        if not isinstance(load_id, int):
            raise HTTPException(
                status_code=422,
                detail="pickup_reschedule requires context.load_id (int)",
            )
        if not isinstance(new_pickup, str):
            raise HTTPException(
                status_code=422,
                detail="pickup_reschedule requires context.new_pickup_time (ISO-8601)",
            )
        try:
            datetime.fromisoformat(new_pickup)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=f"context.new_pickup_time is not parseable: {new_pickup!r}",
            )
        owns_load = any(
            int(r["driver_id"]) == driver_row["id"]
            and int(r["load_id"]) == load_id
            and r.get("status") == "planned"
            for r in schedule
        )
        if not owns_load:
            raise HTTPException(
                status_code=422,
                detail=f"load {load_id} is not in 'planned' status under driver {driver_row['id']}",
            )
    return context


def _build_disruption_description(
    payload: DisruptionRequest,
    driver_row: dict[str, Any],
    context: dict[str, Any],
    loads: list[dict[str, Any]],
) -> str:
    """Per-type description templates (Gap J)."""
    name = str(driver_row.get("name", ""))
    if payload.disruption_type == DisruptionType.TRUCK_BREAKDOWN:
        return (
            f"Truck breakdown for driver {name} in "
            f"{driver_row.get('current_city')}, {driver_row.get('current_state')}"
        )
    if payload.disruption_type == DisruptionType.DRIVER_SICK:
        return (
            f"Driver {name} called in sick (terminal {driver_row.get('terminal')})"
        )
    if payload.disruption_type == DisruptionType.HOME_TIME_CHANGE:
        old = str(driver_row.get("home_time_deadline", ""))
        new = str(context.get("new_deadline", ""))
        return f"Home time change for driver {name}: {old} -> {new}"
    if payload.disruption_type == DisruptionType.PICKUP_RESCHEDULE:
        load_id = int(context["load_id"])
        load = next((l for l in loads if int(l["id"]) == load_id), None)
        old = str(load["pickup_time"]) if load else "?"
        new = str(context.get("new_pickup_time", ""))
        origin = load["origin_city"] if load else "?"
        dest = load["dest_city"] if load else "?"
        return (
            f"Pickup reschedule for load {load_id} ({origin} -> {dest}) on "
            f"driver {name}: {old} -> {new}"
        )
    return f"{payload.disruption_type.value} for driver {name}"


def _engine_constraint_to_api(
    cr: ConstraintResult,
) -> ConstraintCheckResult:
    """Adapt the engine's dataclass into the Pydantic API response model."""
    return ConstraintCheckResult(
        passed=cr.passed,
        constraint_name=cr.constraint_name,
        explanation=cr.explanation,
    )


def _adapt_unassigned(
    raw: dict[str, Any],
) -> UnassignedLoadResponse:
    """Convert engine ``unassigned_loads`` entry to the Pydantic response model."""
    failures = {
        int(d_id): [_engine_constraint_to_api(r) for r in results]
        for d_id, results in raw["constraint_failures_by_driver"].items()
    }
    return UnassignedLoadResponse(
        load_id=int(raw["load_id"]),
        attempted_driver_ids=[int(x) for x in raw["attempted_driver_ids"]],
        constraint_failures_by_driver=failures,
    )


def _adapt_open_gap(raw: dict[str, Any]) -> OpenGapResponse:
    """Convert engine ``open_gaps`` entry to the Pydantic response model."""
    return OpenGapResponse(
        driver_id=int(raw["driver_id"]),
        driver_name=str(raw["driver_name"]),
        location_city=str(raw["location_city"]),
        location_state=str(raw["location_state"]),
        equipment_type=EquipmentType(raw["equipment_type"]),
        available_from=raw["available_from"],
        available_until=raw["available_until"],
        gap_duration_hours=float(raw["gap_duration_hours"]),
    )


async def _persist_engine_result(
    disruption_id: int,
    result: dict[str, Any],
    payload: DisruptionRequest,
    context: dict[str, Any],
) -> None:
    """Persist disruption-direct mutations and engine reassignments to the DB."""
    await _persist_disruption_mutations(payload, context)
    await _persist_schedule_changes(result, payload)
    await _persist_loads_status(result)
    await _persist_disruption_log_update(disruption_id, result)


async def _persist_disruption_mutations(
    payload: DisruptionRequest, context: dict[str, Any],
) -> None:
    """Apply the disruption's direct field mutations (truck/driver/load tables)."""
    driver_id = payload.driver_id
    if payload.disruption_type == DisruptionType.TRUCK_BREAKDOWN:
        await execute_write(
            "UPDATE trucks SET status = 'breakdown' WHERE current_driver_id = ?",
            (driver_id,),
        )
    elif payload.disruption_type == DisruptionType.DRIVER_SICK:
        await execute_write(
            "UPDATE drivers SET status = 'sick' WHERE id = ?", (driver_id,),
        )
    elif payload.disruption_type == DisruptionType.HOME_TIME_CHANGE:
        await execute_write(
            "UPDATE drivers SET home_time_deadline = ? WHERE id = ?",
            (context["new_deadline"], driver_id),
        )
    elif payload.disruption_type == DisruptionType.PICKUP_RESCHEDULE:
        await execute_write(
            "UPDATE loads SET pickup_time = ? WHERE id = ?",
            (context["new_pickup_time"], int(context["load_id"])),
        )


async def _persist_schedule_changes(
    result: dict[str, Any], payload: DisruptionRequest,
) -> None:
    """Transition disrupted rows and insert new reassignment rows."""
    reassignments = {int(r["load_id"]): r for r in result["reassignments"]}
    expanded = set(int(x) for x in result["expanded_disrupted_load_ids"])
    new_assigned_at = datetime.now().isoformat(timespec="seconds")
    for load_id in expanded:
        if load_id in reassignments:
            r = reassignments[load_id]
            await execute_write(
                "UPDATE schedule SET status = 'reassigned' "
                "WHERE load_id = ? AND status = 'disrupted' "
                "AND driver_id = ?",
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
    """Flip ``loads.status`` to 'unassigned' for any load with no reassignment."""
    unassigned_ids = {int(u["load_id"]) for u in result["unassigned_loads"]}
    for load_id in unassigned_ids:
        await execute_write(
            "UPDATE loads SET status = 'unassigned' WHERE id = ?", (load_id,),
        )


async def _persist_disruption_log_update(
    disruption_id: int, result: dict[str, Any],
) -> None:
    """Stamp the disruption_log row with resolved_at, payloads, and cascade_count."""
    payload_json = json.dumps({
        "reassignments": result["reassignments"],
        "open_gaps": result["open_gaps"],
        "unassigned_loads": [
            {
                "load_id": u["load_id"],
                "attempted_driver_ids": u["attempted_driver_ids"],
                "constraint_failures_by_driver": {
                    str(d_id): [
                        {
                            "passed": r.passed,
                            "constraint_name": r.constraint_name,
                            "explanation": r.explanation,
                        } for r in results
                    ]
                    for d_id, results in u["constraint_failures_by_driver"].items()
                },
            }
            for u in result["unassigned_loads"]
        ],
    }, default=str)
    await execute_write(
        "UPDATE disruption_log SET resolved_at = ?, "
        "reassignments_json = ?, cascade_count = ? WHERE id = ?",
        (datetime.now().isoformat(timespec="seconds"), payload_json,
         int(result["cascade_count"]), disruption_id),
    )


async def _load_lookup_maps() -> tuple[dict[int, DriverResponse], dict[int, LoadResponse]]:
    """Build (drivers_by_id, loads_by_id) from the current DB state."""
    driver_rows = await execute_query("SELECT * FROM drivers")
    load_rows = await execute_query("SELECT * FROM loads")
    drivers = {r["id"]: DriverResponse(**dict(r)) for r in driver_rows}
    loads = {r["id"]: LoadResponse(**dict(r)) for r in load_rows}
    return drivers, loads


async def _build_disruption_result(
    disruption_id: int,
    disruption_type: DisruptionType,
    triggered_at: datetime,
    resolved_at: datetime | None,
    result: dict[str, Any],
) -> DisruptionResultResponse:
    """Assemble the API-ready result from the engine output."""
    drivers, loads = await _load_lookup_maps()
    schedule_rows = await execute_query("SELECT * FROM schedule")
    enriched = _enrich_schedule_rows(
        [dict(r) for r in schedule_rows], drivers, loads,
    )
    return DisruptionResultResponse(
        disruption_id=disruption_id,
        disruption_type=disruption_type,
        triggered_at=triggered_at,
        resolved_at=resolved_at,
        optimized_schedule=enriched,
        reassignments=[ReassignmentEntry(**r) for r in result["reassignments"]],
        cascade_count=int(result["cascade_count"]),
        open_gaps=[_adapt_open_gap(g) for g in result["open_gaps"]],
        unassigned_loads=[_adapt_unassigned(u) for u in result["unassigned_loads"]],
        constraint_report=[
            _engine_constraint_to_api(r) for r in result["constraint_report"]
        ],
        solve_status=str(result["solve_status"]),
        solve_time_ms=int(result["solve_time_ms"]),
    )


def _state_open_gap_to_api(g: dict[str, Any]) -> OpenGapResponse:
    """Adapt a state.open_gaps entry (gap_hours) back to the API shape."""
    return OpenGapResponse(
        driver_id=int(g["driver_id"]),
        driver_name=str(g.get("driver_name", "")),
        location_city=str(g["location_city"]),
        location_state=str(g["location_state"]),
        equipment_type=EquipmentType(str(g["equipment_type"])),
        available_from=datetime.fromisoformat(str(g["available_from"])),
        available_until=datetime.fromisoformat(str(g["available_until"])),
        gap_duration_hours=float(g.get("gap_hours", g.get("gap_duration_hours", 0.0))),
    )


def _state_constraint_report_to_api(
    report: list[dict[str, Any]],
) -> list[ConstraintCheckResult]:
    """Hydrate state.constraint_report dicts into ConstraintCheckResult."""
    return [
        ConstraintCheckResult(
            passed=bool(r["passed"]),
            constraint_name=str(r["constraint_name"]),
            explanation=str(r["explanation"]),
        )
        for r in report
    ]


def _selected_to_api(
    sel: dict[str, Any] | None,
) -> SelectedLoadResponse | None:
    """Wrap state.selected_load into the API model (handles repositioning)."""
    if not sel:
        return None
    return SelectedLoadResponse(
        load_board_id=sel.get("load_board_id"),
        load=sel.get("load"),
        scoring=sel.get("scoring"),
        constraint_report=_state_constraint_report_to_api(
            sel.get("constraint_report") or []
        ),
        reasoning=sel.get("reasoning"),
        gap=sel.get("gap"),
        recommendation=sel.get("recommendation"),
    )


async def _agent_decisions_for(disruption_id: int) -> list[AgentDecisionResponse]:
    """Read all agent_decisions rows for a disruption (Test 11 verification)."""
    rows = await execute_query(
        "SELECT * FROM agent_decisions WHERE disruption_id = ? ORDER BY id",
        (disruption_id,),
    )
    return [AgentDecisionResponse(**dict(r)) for r in rows]


async def _resolved_at_for(disruption_id: int) -> datetime | None:
    """Read disruption_log.resolved_at (or None if not yet stamped)."""
    row = await execute_query_one(
        "SELECT resolved_at FROM disruption_log WHERE id = ?", (disruption_id,),
    )
    if row is None or not row["resolved_at"]:
        return None
    return datetime.fromisoformat(row["resolved_at"])


async def _build_phase3_disruption_result(
    disruption_id: int,
    disruption_type: DisruptionType,
    triggered_at: datetime,
    state: dict[str, Any],
) -> DisruptionResultResponse:
    """Build the Phase 3 result wrapper from a fresh post-trigger DispatchState."""
    drivers, loads = await _load_lookup_maps()
    schedule_rows = await execute_query("SELECT * FROM schedule")
    enriched = _enrich_schedule_rows(
        [dict(r) for r in schedule_rows], drivers, loads,
    )
    resolved_at = await _resolved_at_for(disruption_id)
    decisions = await _agent_decisions_for(disruption_id)
    return DisruptionResultResponse(
        disruption_id=disruption_id,
        disruption_type=disruption_type,
        triggered_at=triggered_at,
        resolved_at=resolved_at,
        optimized_schedule=enriched,
        reassignments=[
            ReassignmentEntry(**{
                k: r[k] for k in
                ("load_id", "original_driver_id", "new_driver_id", "reason")
            })
            for r in (state.get("reassignments") or [])
        ],
        cascade_count=int(state.get("cascade_count", 0)),
        open_gaps=[_state_open_gap_to_api(g) for g in state.get("open_gaps") or []],
        unassigned_loads=[],
        constraint_report=_state_constraint_report_to_api(
            state.get("constraint_report") or []
        ),
        solve_status=str(state.get("solve_status", "")),
        solve_time_ms=int(state.get("solve_time_ms", 0)),
        replanning_explanation=str(state.get("replanning_explanation", "")),
        market_briefs={
            k: MarketBriefResponse(**v)
            for k, v in (state.get("market_briefs") or {}).items()
        },
        scored_loads=[
            ScoredLoadResponse(
                load_board_id=int(s["load_board_id"]),
                load=s.get("load") or {},
                scoring=s.get("scoring") or {},
                constraint_report=_state_constraint_report_to_api(
                    s.get("constraint_report") or []
                ),
            )
            for s in state.get("scored_loads") or []
        ],
        selected_load=_selected_to_api(state.get("selected_load")),
        broker_email=str(state.get("broker_email", "")),
        negotiation_strategy=str(state.get("negotiation_strategy", "")),
        trace_log=list(state.get("trace_log") or []),
        approval_status=str(state.get("approval_status", "")),
        override_details=state.get("override_details"),
        agent_decisions=decisions,
    )


async def _build_phase3_response_from_state(
    disruption_id: int, state: dict[str, Any],
) -> DisruptionResultResponse:
    """Used by the resume endpoints; reads triggered_at + disruption_type from DB."""
    row = await execute_query_one(
        "SELECT disruption_type, triggered_at FROM disruption_log WHERE id = ?",
        (disruption_id,),
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Disruption {disruption_id} not found",
        )
    triggered_at = datetime.fromisoformat(row["triggered_at"])
    disruption_type = DisruptionType(row["disruption_type"])
    return await _build_phase3_disruption_result(
        disruption_id, disruption_type, triggered_at, state,
    )


@app.post(
    f"{API_PREFIX}/disruptions/trigger",
    response_model=SuccessSingle[DisruptionResultResponse],
)
async def trigger_disruption(
    payload: DisruptionRequest,
) -> SuccessSingle[DisruptionResultResponse]:
    """Apply a disruption, run the optimizer + agent pipeline, return the result.

    The endpoint owns input validation, the ``disruption_log`` INSERT, and
    ``tracer.start_flow`` (Gap A); the LangGraph supervisor owns engine call,
    persistence, agent orchestration, and HITL persistence.
    """
    driver_row = await execute_query_one(
        "SELECT * FROM drivers WHERE id = ?", (payload.driver_id,),
    )
    if driver_row is None:
        raise HTTPException(
            status_code=404, detail=f"Driver {payload.driver_id} not found",
        )
    schedule_rows = [dict(r) for r in await execute_query("SELECT * FROM schedule")]
    load_rows = [dict(r) for r in await execute_query("SELECT * FROM loads")]
    context = _validate_disruption_payload(
        payload, dict(driver_row), load_rows, schedule_rows,
    )
    description = _build_disruption_description(
        payload, dict(driver_row), context, load_rows,
    )
    triggered_at = datetime.now()
    disruption_id = await execute_write(
        "INSERT INTO disruption_log (driver_id, disruption_type, description, "
        "context, triggered_at, resolved_at, reassignments_json, cascade_count) "
        "VALUES (?, ?, ?, ?, ?, NULL, '[]', 0)",
        (payload.driver_id, payload.disruption_type.value, description,
         json.dumps(context or {}), triggered_at.isoformat(timespec="seconds")),
    )
    tracer_start_flow(disruption_id)
    state = await supervisor_module.run_disruption_flow(payload, disruption_id)
    response = await _build_phase3_disruption_result(
        disruption_id, payload.disruption_type, triggered_at, state,
    )
    return SuccessSingle[DisruptionResultResponse](data=response)


@app.post(
    f"{API_PREFIX}/decisions/{{disruption_id}}/approve",
    response_model=SuccessSingle[DisruptionResultResponse],
)
async def approve_decision(
    disruption_id: int,
) -> SuccessSingle[DisruptionResultResponse]:
    """Apply load_scout's recommendation: book it + forward-roll the driver."""
    state = await supervisor_module.handle_approval(disruption_id, "approve")
    response = await _build_phase3_response_from_state(disruption_id, state)
    return SuccessSingle[DisruptionResultResponse](data=response)


@app.post(
    f"{API_PREFIX}/decisions/{{disruption_id}}/reject",
    response_model=SuccessSingle[DisruptionResultResponse],
)
async def reject_decision(
    disruption_id: int,
) -> SuccessSingle[DisruptionResultResponse]:
    """Drop the current pick + advance to the next-best scored load."""
    state = await supervisor_module.handle_approval(disruption_id, "reject")
    response = await _build_phase3_response_from_state(disruption_id, state)
    return SuccessSingle[DisruptionResultResponse](data=response)


@app.post(
    f"{API_PREFIX}/decisions/{{disruption_id}}/override",
    response_model=SuccessSingle[DisruptionResultResponse],
)
async def override_decision(
    disruption_id: int, body: OverrideRequest,
) -> SuccessSingle[DisruptionResultResponse]:
    """Apply a dispatcher-chosen load_board entry (skips feasibility checks)."""
    lb_row = await execute_query_one(
        "SELECT * FROM load_board WHERE id = ?", (body.load_board_id,),
    )
    if lb_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"load_board entry {body.load_board_id} not found",
        )
    state = await supervisor_module.handle_approval(
        disruption_id, "override",
        {"load_board_id": body.load_board_id, "reason": body.reason},
    )
    response = await _build_phase3_response_from_state(disruption_id, state)
    return SuccessSingle[DisruptionResultResponse](data=response)


@app.get(
    f"{API_PREFIX}/decisions/{{disruption_id}}/state",
    response_model=SuccessSingle[DisruptionResultResponse],
)
async def get_decision_state(
    disruption_id: int,
) -> SuccessSingle[DisruptionResultResponse]:
    """Return the saved DispatchState (whichever HITL gate it stopped at)."""
    state = await supervisor_module.load_dispatch_state(disruption_id)
    if state is None:
        raise HTTPException(
            status_code=404,
            detail=f"No saved DispatchState for disruption {disruption_id}",
        )
    response = await _build_phase3_response_from_state(disruption_id, state)
    return SuccessSingle[DisruptionResultResponse](data=response)


@app.post(
    f"{API_PREFIX}/schedule/monitor",
    response_model=SuccessList[ProactiveAlertResponse],
)
async def schedule_monitor_endpoint() -> SuccessList[ProactiveAlertResponse]:
    """Run the proactive scan over current schedule + load_board state."""
    alerts_raw = await schedule_monitor_module.scan()
    alerts = [ProactiveAlertResponse(**a) for a in alerts_raw]
    return SuccessList[ProactiveAlertResponse](
        data=alerts, pagination=_paginate_all(alerts),
    )


@app.get(
    f"{API_PREFIX}/disruptions/{{disruption_id}}/result",
    response_model=SuccessSingle[DisruptionResultResponse],
)
async def get_disruption_result(
    disruption_id: int,
) -> SuccessSingle[DisruptionResultResponse]:
    """Return the stored result for a past disruption (no re-run).

    Phase 3: if ``dispatch_state_json`` is present (Phase 3 trigger), hydrate
    the full agent-output response from it so spec Test 11 can verify
    ``agent_decisions`` rows entirely through this endpoint. If the column is
    NULL (Phase 2-only legacy row), fall back to the engine-only response shape.
    """
    row = await execute_query_one(
        "SELECT * FROM disruption_log WHERE id = ?", (disruption_id,),
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Disruption {disruption_id} not found",
        )
    triggered_at = datetime.fromisoformat(row["triggered_at"])
    state_json = row["dispatch_state_json"] if "dispatch_state_json" in row.keys() else None
    if state_json:
        state = json.loads(state_json)
        response = await _build_phase3_disruption_result(
            disruption_id, DisruptionType(row["disruption_type"]),
            triggered_at, state,
        )
        return SuccessSingle[DisruptionResultResponse](data=response)

    payload = json.loads(row["reassignments_json"] or "{}")
    if isinstance(payload, list):
        payload = {"reassignments": payload, "open_gaps": [], "unassigned_loads": []}
    completed = await execute_query_one(
        "SELECT * FROM trace_log WHERE disruption_id = ? AND event_type = 'completed' "
        "ORDER BY timestamp DESC LIMIT 1",
        (disruption_id,),
    )
    completed_details = (
        json.loads(completed["details_json"]) if completed and completed["details_json"]
        else {}
    )
    resolved_at = (
        datetime.fromisoformat(row["resolved_at"]) if row["resolved_at"] else None
    )
    fake_result = {
        "reassignments": payload.get("reassignments", []),
        "cascade_count": int(row["cascade_count"]),
        "open_gaps": payload.get("open_gaps", []),
        "unassigned_loads": _rehydrate_unassigned(payload.get("unassigned_loads", [])),
        "constraint_report": [],
        "solve_status": str(completed_details.get("solve_status", "unknown")),
        "solve_time_ms": int(completed["duration_ms"]) if completed and completed["duration_ms"] else 0,
    }
    decisions = await _agent_decisions_for(disruption_id)
    response = await _build_disruption_result(
        disruption_id, DisruptionType(row["disruption_type"]),
        triggered_at, resolved_at, fake_result,
    )
    response = response.model_copy(update={"agent_decisions": decisions})
    return SuccessSingle[DisruptionResultResponse](data=response)


def _rehydrate_unassigned(stored: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert stored unassigned_loads (with serialized ConstraintCheckResult dicts)
    back into the engine-shape dict expected by ``_adapt_unassigned``."""
    out: list[dict[str, Any]] = []
    for u in stored:
        failures = {}
        for d_id, results in u.get("constraint_failures_by_driver", {}).items():
            failures[int(d_id)] = [
                ConstraintResult(
                    passed=bool(r["passed"]),
                    constraint_name=str(r["constraint_name"]),
                    explanation=str(r["explanation"]),
                )
                for r in results
            ]
        out.append({
            "load_id": int(u["load_id"]),
            "attempted_driver_ids": [int(x) for x in u.get("attempted_driver_ids", [])],
            "constraint_failures_by_driver": failures,
        })
    return out


def _load_board_as_load(lb: dict[str, Any]) -> dict[str, Any]:
    """Adapt a ``load_board`` row into the load-shaped dict the engine expects.

    The engine and the constraint checks key off ``pickup_time`` and
    ``pickup_window_end``; ``load_board`` only has the latter two.
    Mapping ``pickup_time`` to ``pickup_window_start`` keeps overlap and
    available-time math sensible while ``pickup_window_end`` is still
    used for the pickup-window deadline check.
    """
    return {
        "id": int(lb["id"]),
        "rate": float(lb["rate"]),
        "rate_per_mile": float(lb["rate_per_mile"]),
        "distance_miles": float(lb["distance_miles"]),
        "weight_lbs": int(lb["weight_lbs"]),
        "equipment_required": str(lb["equipment_required"]),
        "origin_city": str(lb["origin_city"]),
        "origin_state": str(lb["origin_state"]),
        "dest_city": str(lb["dest_city"]),
        "dest_state": str(lb["dest_state"]),
        "pickup_time": lb["pickup_window_start"],
        "pickup_window_start": lb["pickup_window_start"],
        "pickup_window_end": lb["pickup_window_end"],
        "delivery_time": lb["delivery_time"],
        "estimated_dwell_hours": float(lb["estimated_dwell_hours"]),
    }


async def _fetch_driver_truck(
    driver_id: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch the (driver, truck) pair; raise 404 if either is missing."""
    driver_row = await execute_query_one(
        "SELECT * FROM drivers WHERE id = ?", (driver_id,),
    )
    if driver_row is None:
        raise HTTPException(status_code=404, detail=f"Driver {driver_id} not found")
    truck_row = await execute_query_one(
        "SELECT * FROM trucks WHERE id = ?", (int(driver_row["truck_id"]),),
    )
    if truck_row is None:
        raise HTTPException(
            status_code=500,
            detail=f"Truck {driver_row['truck_id']} for driver {driver_id} missing",
        )
    return dict(driver_row), dict(truck_row)


async def _fetch_load_board_entry(load_board_id: int) -> dict[str, Any]:
    """Fetch a single ``load_board`` row; 404 if missing."""
    row = await execute_query_one(
        "SELECT * FROM load_board WHERE id = ?", (load_board_id,),
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"Load board entry {load_board_id} not found",
        )
    return dict(row)


async def _fetch_carrier_settings_dict() -> dict[str, Any]:
    """Fetch the single carrier_settings row as a plain dict."""
    row = await execute_query_one("SELECT * FROM carrier_settings WHERE id = 1")
    if row is None:
        raise HTTPException(status_code=500, detail="carrier_settings missing")
    return dict(row)


async def _driver_schedule_with_loads(driver_id: int) -> list[dict[str, Any]]:
    """Return this driver's schedule rows joined with their load fields."""
    rows = await execute_query(
        "SELECT s.id AS schedule_id, s.driver_id, s.load_id, s.status, "
        "l.pickup_time, l.delivery_time, l.origin_city, l.origin_state, "
        "l.dest_city, l.dest_state "
        "FROM schedule s JOIN loads l ON l.id = s.load_id "
        "WHERE s.driver_id = ?",
        (driver_id,),
    )
    return [dict(r) for r in rows]


@app.get(
    f"{API_PREFIX}/optimizer/score-load",
    response_model=SuccessSingle[ScoreLoadResponse],
)
async def score_load_endpoint(
    driver_id: int = Query(...),
    load_board_id: int = Query(...),
) -> SuccessSingle[ScoreLoadResponse]:
    """Score a (driver, load_board entry) pair with the full breakdown.

    ``profit_range`` is computed once across the entire ``load_board``
    so the percentile is meaningful (Gap E fallback to 50.0 when min
    equals max). ``current_time`` is wall-clock for interactive use.
    """
    driver, truck = await _fetch_driver_truck(driver_id)
    lb = await _fetch_load_board_entry(load_board_id)
    settings = await _fetch_carrier_settings_dict()
    market = await execute_query_one(
        "SELECT * FROM market_conditions WHERE city = ?", (lb["dest_city"],),
    )
    schedule = await _driver_schedule_with_loads(driver_id)
    lb_rows = [dict(r) for r in await execute_query(
        "SELECT * FROM load_board WHERE status = 'available'"
    )]
    lb_loads = [_load_board_as_load(r) for r in lb_rows]
    profits = [
        engine_module.pair_net_profit(driver, l, settings, DRIVE_TIMES)
        for l in lb_loads
    ]
    profit_range = (min(profits), max(profits)) if profits else (0.0, 0.0)
    breakdown = score_load(
        driver, truck, _load_board_as_load(lb),
        settings, dict(market) if market else None, DRIVE_TIMES,
        profit_range=profit_range,
        schedule=schedule, current_time=datetime.now(),
    )
    return SuccessSingle[ScoreLoadResponse](
        data=ScoreLoadResponse(
            driver_id=driver_id, load_board_id=load_board_id,
            scoring=ScoringBreakdown(**breakdown),
        )
    )


@app.get(
    f"{API_PREFIX}/optimizer/check-constraints",
    response_model=SuccessList[ConstraintCheckResult],
)
async def check_constraints_endpoint(
    driver_id: int = Query(...),
    load_board_id: int = Query(...),
) -> SuccessList[ConstraintCheckResult]:
    """Run all 7 hard constraints for a driver-load_board pair."""
    driver, truck = await _fetch_driver_truck(driver_id)
    lb = await _fetch_load_board_entry(load_board_id)
    settings = await _fetch_carrier_settings_dict()
    schedule = await _driver_schedule_with_loads(driver_id)
    raw = check_all_hard_constraints(
        driver, truck, _load_board_as_load(lb), settings, DRIVE_TIMES,
        schedule, datetime.now(),
    )
    items = [_engine_constraint_to_api(r) for r in raw]
    return SuccessList[ConstraintCheckResult](
        data=items, pagination=_paginate_all(items),
    )


@app.get(
    f"{API_PREFIX}/optimizer/feasible-loads",
    response_model=SuccessList[FeasibleLoadResponse],
)
async def feasible_loads_endpoint(
    driver_id: int = Query(...),
) -> SuccessList[FeasibleLoadResponse]:
    """Return every available load_board entry where every constraint passes.

    Sorted by ``scoring.final_score`` descending so the dispatcher sees
    the highest-value compatible loads first.
    """
    driver, truck = await _fetch_driver_truck(driver_id)
    settings = await _fetch_carrier_settings_dict()
    schedule = await _driver_schedule_with_loads(driver_id)
    market_lookup = {
        str(r["city"]): dict(r)
        for r in await execute_query("SELECT * FROM market_conditions")
    }
    lb_rows = [
        _load_board_as_load(dict(r))
        for r in await execute_query(
            "SELECT * FROM load_board WHERE status = 'available'"
        )
    ]
    feasible = _filter_feasible_loads(driver, truck, lb_rows, settings, schedule)
    if not feasible:
        return SuccessList[FeasibleLoadResponse](data=[], pagination=_paginate_all([]))
    profits = [
        engine_module.pair_net_profit(driver, l, settings, DRIVE_TIMES)
        for l, _ in feasible
    ]
    profit_range = (min(profits), max(profits)) if profits else (0.0, 0.0)
    items = _build_feasible_responses(
        driver, truck, feasible, settings, market_lookup, profit_range, schedule,
    )
    items.sort(key=lambda f: f.scoring.final_score, reverse=True)
    return SuccessList[FeasibleLoadResponse](
        data=items, pagination=_paginate_all(items),
    )


def _filter_feasible_loads(
    driver: dict[str, Any], truck: dict[str, Any],
    lb_loads: list[dict[str, Any]], settings: dict[str, Any],
    schedule: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], list[ConstraintResult]]]:
    """Return load_board entries that pass all 7 hard constraints."""
    now = datetime.now()
    out: list[tuple[dict[str, Any], list[ConstraintResult]]] = []
    for load in lb_loads:
        results = check_all_hard_constraints(
            driver, truck, load, settings, DRIVE_TIMES, schedule, now,
        )
        if all(r.passed for r in results):
            out.append((load, results))
    return out


def _build_feasible_responses(
    driver: dict[str, Any], truck: dict[str, Any],
    feasible: list[tuple[dict[str, Any], list[ConstraintResult]]],
    settings: dict[str, Any], market_lookup: dict[str, dict[str, Any]],
    profit_range: tuple[float, float], schedule: list[dict[str, Any]],
) -> list[FeasibleLoadResponse]:
    """Score each feasible load and wrap into the response model."""
    now = datetime.now()
    out: list[FeasibleLoadResponse] = []
    for load, results in feasible:
        market = market_lookup.get(str(load["dest_city"]))
        breakdown = score_load(
            driver, truck, load, settings, market, DRIVE_TIMES,
            profit_range=profit_range, schedule=schedule, current_time=now,
        )
        out.append(FeasibleLoadResponse(
            load_board_id=int(load["id"]),
            scoring=ScoringBreakdown(**breakdown),
            constraint_report=[_engine_constraint_to_api(r) for r in results],
        ))
    return out


@app.get(
    f"{API_PREFIX}/schedule/gaps",
    response_model=SuccessList[OpenGapResponse],
)
async def list_schedule_gaps() -> SuccessList[OpenGapResponse]:
    """Scan the current schedule and return every gap >= 4h per driver."""
    drivers = {int(r["id"]): dict(r) for r in await execute_query("SELECT * FROM drivers")}
    trucks = {int(r["id"]): dict(r) for r in await execute_query("SELECT * FROM trucks")}
    loads = {int(r["id"]): dict(r) for r in await execute_query("SELECT * FROM loads")}
    schedule = [dict(r) for r in await execute_query("SELECT * FROM schedule")]
    raw_gaps = engine_module._detect_open_gaps(
        drivers, trucks, schedule, loads, datetime.now(),
    )
    items = [_adapt_open_gap(g) for g in raw_gaps]
    return SuccessList[OpenGapResponse](
        data=items, pagination=_paginate_all(items),
    )


# ---------------------------------------------------------------------------
# Phase 4 — Eval endpoints (dict[str, Any] payloads, see plan Gap 10)
# ---------------------------------------------------------------------------

_GRADE_GPA: dict[str, float] = {"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.0, "F": 0.0}


@app.get(
    f"{API_PREFIX}/evals/run-scenarios",
    response_model=SuccessSingle[dict[str, Any]],
)
async def run_scenarios_endpoint() -> SuccessSingle[dict[str, Any]]:
    """Run the 8 Phase 4 scenario tests and restore the demo DB on the way out.

    The runner itself calls :func:`reset_and_seed` between every TC and once
    more in its ``finally`` so the database is back at the demo seed before
    this endpoint returns — even when one or more TCs fail.
    """
    import time

    t0 = time.perf_counter()
    summary = await scenarios_module.run_all_scenarios()
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    payload: dict[str, Any] = {
        **summary,
        "execution_time_ms": elapsed_ms,
        "note": (
            "This endpoint resets the database 8 times and runs the full "
            f"pipeline; expect ~{max(1, elapsed_ms // 1000)}s wall-clock."
        ),
    }
    return SuccessSingle[dict[str, Any]](data=payload)


@app.get(
    f"{API_PREFIX}/evals/decision-quality",
    response_model=SuccessSingle[dict[str, Any]],
)
async def decision_quality_endpoint() -> SuccessSingle[dict[str, Any]]:
    """Return aggregate A-F counts plus a split-half trend signal.

    Trend rules (Gap 9):

    * ``insufficient_data`` when ``total_graded < 4``.
    * Otherwise split graded rows ordered by ``created_at`` into halves and
      compare GPA — ``improving`` if the recent half is >= 0.3 grade points
      higher, ``degrading`` if lower by the same margin, ``stable`` in
      between.
    """
    rows = [
        dict(r) for r in await execute_query(
            "SELECT quality_grade, created_at FROM agent_decisions "
            "WHERE agent_name = 'load_scout' "
            "AND quality_grade IN ('A','B','C','D','F') "
            "ORDER BY created_at ASC"
        )
    ]
    counts = {g: 0 for g in ("A", "B", "C", "D", "F")}
    for r in rows:
        g = str(r.get("quality_grade", ""))
        if g in counts:
            counts[g] += 1
    total_graded = sum(counts.values())
    average_grade = _average_grade_letter(counts, total_graded)
    trend = _grade_trend(rows)
    payload: dict[str, Any] = {
        "counts": counts,
        "total_graded": total_graded,
        "average_grade": average_grade,
        "trend": trend,
    }
    return SuccessSingle[dict[str, Any]](data=payload)


@app.get(
    f"{API_PREFIX}/evals/override-analysis",
    response_model=SuccessSingle[dict[str, Any]],
)
async def override_analysis_endpoint() -> SuccessSingle[dict[str, Any]]:
    """Return aggregate override patterns and weight recommendations."""
    payload = await override_tracker_module.analyze_override_patterns()
    return SuccessSingle[dict[str, Any]](data=payload)


@app.get(
    f"{API_PREFIX}/evals/summary",
    response_model=SuccessSingle[dict[str, Any]],
)
async def evals_summary_endpoint() -> SuccessSingle[dict[str, Any]]:
    """Roll up decision quality, overrides, and a system_health_score."""
    quality_payload = (await decision_quality_endpoint()).data
    overrides_payload = (await override_analysis_endpoint()).data
    total_graded = int(quality_payload.get("total_graded", 0) or 0)
    counts = quality_payload.get("counts") or {}
    a_plus_b = int(counts.get("A", 0)) + int(counts.get("B", 0))
    health = (
        round((a_plus_b / total_graded) * 100.0, 2)
        if total_graded else 0.0
    )
    payload: dict[str, Any] = {
        "decision_quality": quality_payload,
        "override_analysis": overrides_payload,
        "system_health_score": health,
    }
    return SuccessSingle[dict[str, Any]](data=payload)


def _average_grade_letter(
    counts: dict[str, int], total_graded: int,
) -> str:
    """GPA -> letter: round to nearest grade boundary (A=4, B=3, C=2, D=1, F=0)."""
    if total_graded == 0:
        return "N/A"
    gpa = sum(_GRADE_GPA[g] * n for g, n in counts.items()) / total_graded
    if gpa >= 3.5:
        return "A"
    if gpa >= 2.5:
        return "B"
    if gpa >= 1.5:
        return "C"
    if gpa >= 0.5:
        return "D"
    return "F"


def _grade_trend(rows: list[dict[str, Any]]) -> str:
    """Split-half GPA comparison; 0.3-point threshold per plan."""
    total = len(rows)
    if total < 4:
        return "insufficient_data"
    half = total // 2
    earlier = rows[:half]
    later = rows[-half:]
    earlier_gpa = sum(_GRADE_GPA.get(str(r["quality_grade"]), 0.0)
                      for r in earlier) / max(len(earlier), 1)
    later_gpa = sum(_GRADE_GPA.get(str(r["quality_grade"]), 0.0)
                    for r in later) / max(len(later), 1)
    delta = later_gpa - earlier_gpa
    if delta >= 0.3:
        return "improving"
    if delta <= -0.3:
        return "degrading"
    return "stable"
