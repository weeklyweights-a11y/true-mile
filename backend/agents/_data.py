"""Shared DB-fetch + load-shape adapter helpers used by multiple agents.

Phase 3 agents (load_scout, schedule_monitor) and the supervisor's
``apply_disruption_node`` all need to (a) translate ``load_board`` rows into
the load-shaped dict the engine and constraint checks expect, and (b) join
schedule rows with loads for ``driver_available_at`` math.

These helpers are intentionally thin and live next to the agents (not in
``backend.optimizer``) because they are agent-orchestration concerns: they
adapt persistence schemas to in-memory shapes the optimizer already accepts.
The optimizer itself stays oblivious per .cursorrules layer separation.
"""

from __future__ import annotations

from typing import Any

from backend.database import execute_query, execute_query_one


def load_board_as_load(lb: dict[str, Any]) -> dict[str, Any]:
    """Adapt a load_board row to the load-shaped dict engine + constraints expect.

    The engine keys off ``pickup_time``; load_board only has
    ``pickup_window_start`` / ``pickup_window_end``. We map ``pickup_time`` to
    ``pickup_window_start`` so overlap and earliest-arrival math work, while
    ``pickup_window_end`` still drives the pickup-window deadline check.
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
        "broker_name": str(lb.get("broker_name", "")),
        "broker_email": str(lb.get("broker_email", "")),
    }


async def fetch_driver(driver_id: int) -> dict[str, Any] | None:
    """Fetch a single driver row as a plain dict, or None if missing."""
    row = await execute_query_one(
        "SELECT * FROM drivers WHERE id = ?", (driver_id,)
    )
    return dict(row) if row else None


async def fetch_truck(truck_id: int) -> dict[str, Any] | None:
    """Fetch a single truck row as a plain dict, or None if missing."""
    row = await execute_query_one(
        "SELECT * FROM trucks WHERE id = ?", (truck_id,)
    )
    return dict(row) if row else None


async def fetch_carrier_settings() -> dict[str, Any]:
    """Fetch the singleton carrier_settings row. Raises RuntimeError if missing."""
    row = await execute_query_one(
        "SELECT * FROM carrier_settings WHERE id = 1"
    )
    if row is None:
        raise RuntimeError("carrier_settings row id=1 is missing")
    return dict(row)


async def fetch_available_load_board() -> list[dict[str, Any]]:
    """Fetch every load_board row whose status is 'available'."""
    rows = await execute_query(
        "SELECT * FROM load_board WHERE status = 'available'"
    )
    return [dict(r) for r in rows]


async def fetch_market_conditions_by_city() -> dict[str, dict[str, Any]]:
    """Index market_conditions rows by city name (the key score_load expects)."""
    rows = await execute_query("SELECT * FROM market_conditions")
    return {str(r["city"]): dict(r) for r in rows}


async def driver_schedule_with_loads(driver_id: int) -> list[dict[str, Any]]:
    """Return driver's schedule rows joined with load fields needed by scoring."""
    rows = await execute_query(
        "SELECT s.id AS schedule_id, s.driver_id, s.load_id, s.status, "
        "l.pickup_time, l.delivery_time, l.origin_city, l.origin_state, "
        "l.dest_city, l.dest_state "
        "FROM schedule s JOIN loads l ON l.id = s.load_id "
        "WHERE s.driver_id = ?",
        (driver_id,),
    )
    return [dict(r) for r in rows]
