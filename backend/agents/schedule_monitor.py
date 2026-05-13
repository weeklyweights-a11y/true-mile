"""Schedule Monitor — proactive open-gap discovery (no graph node).

Independent helper exposed via ``POST /api/v1/schedule/monitor``. Per .cursorrules
layer separation it does NOT import from ``supervisor.py`` and is NOT registered
as a LangGraph node.

Steps per spec line 196-216:
1. Load drivers / trucks / loads / schedule from DB.
2. Reuse [backend/optimizer/engine.py](backend/optimizer/engine.py)
   ``_detect_open_gaps`` against the current week's deterministic ``current_time``
   (``current_week_monday``).
3. For each gap: filter ``load_board`` via the constraint checks; if any
   feasible loads, score them and take the top.
4. Build an alert dict with driver name, gap details, top match, and urgency.
5. Generate a single-paragraph alert text via Gemini; stub fallback templated.
6. Sort by urgency rank then descending ``gap_hours`` so the dispatcher sees
   the largest unfilled gap at the top.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.agents._data import (
    fetch_carrier_settings,
    fetch_market_conditions_by_city,
    load_board_as_load,
)
from backend.agents.llm_client import call_gemini, fallback_warn
from backend.database import execute_query
from backend.drive_times import DRIVE_TIMES
from backend.optimizer import engine as engine_module
from backend.optimizer.constraints import check_all_hard_constraints
from backend.optimizer.scoring import score_load
from backend.seed import current_week_monday


_SYSTEM_PROMPT: str = (
    "You are a proactive dispatch monitor surfacing open-truck opportunities "
    "the dispatcher might miss. Write a single paragraph (3-4 sentences) per "
    "alert that names the driver, the gap city + duration, the top recommended "
    "load with rate per mile, and explicitly states whether to act now or "
    "plan ahead. Be specific. Cite numbers. No bullet lists."
)


_URGENCY_ACT_NOW: str = "act now"
_URGENCY_PLAN_AHEAD: str = "plan ahead"
_URGENCY_LOW: str = "low priority"

_URGENCY_RANK: dict[str, int] = {
    _URGENCY_ACT_NOW: 0,
    _URGENCY_PLAN_AHEAD: 1,
    _URGENCY_LOW: 2,
}


def _classify_urgency(
    gap: dict[str, Any],
    market_for_origin: dict[str, Any] | None,
    now: datetime,
) -> str:
    """Spec rules: past peak / market dropping = act now; >24h ahead = plan ahead."""
    available_from = str(gap.get("available_from", ""))
    try:
        gap_start = datetime.fromisoformat(available_from)
    except ValueError:
        gap_start = now
    hours_ahead = (gap_start - now).total_seconds() / 3600.0

    if market_for_origin:
        peak_end = str(market_for_origin.get("peak_hours_end", "14:00"))
        try:
            end_h, end_m = (int(x) for x in peak_end.split(":"))
            past_peak = (
                now.hour > end_h
                or (now.hour == end_h and now.minute >= end_m)
            )
        except ValueError:
            past_peak = False
        capacity = int(market_for_origin.get("capacity_score", 0))
        if past_peak and capacity < 5:
            return _URGENCY_ACT_NOW

    if hours_ahead > 24:
        return _URGENCY_PLAN_AHEAD
    if hours_ahead < 4:
        return _URGENCY_ACT_NOW
    return _URGENCY_LOW


async def _load_state_lookups() -> tuple[
    dict[int, dict[str, Any]], dict[int, dict[str, Any]],
    dict[int, dict[str, Any]], list[dict[str, Any]],
]:
    """Bulk-fetch drivers / trucks / loads / schedule for the engine's helpers."""
    drivers = {
        int(r["id"]): dict(r)
        for r in await execute_query("SELECT * FROM drivers")
    }
    trucks = {
        int(r["id"]): dict(r)
        for r in await execute_query("SELECT * FROM trucks")
    }
    loads = {
        int(r["id"]): dict(r)
        for r in await execute_query("SELECT * FROM loads")
    }
    schedule = [
        dict(r) for r in await execute_query(
            "SELECT * FROM schedule WHERE status NOT IN ('completed', 'reassigned')"
        )
    ]
    return drivers, trucks, loads, schedule


async def _driver_schedule_with_loads_for(
    driver_id: int, schedule: list[dict[str, Any]],
    loads_by_id: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build the per-driver join the constraint checker expects."""
    out: list[dict[str, Any]] = []
    for row in schedule:
        if int(row.get("driver_id", -1)) != driver_id:
            continue
        load = loads_by_id.get(int(row["load_id"]))
        if not load:
            continue
        out.append({
            "schedule_id": int(row["id"]),
            "driver_id": int(row["driver_id"]),
            "load_id": int(row["load_id"]),
            "status": str(row.get("status", "")),
            "pickup_time": load.get("pickup_time"),
            "delivery_time": load.get("delivery_time"),
            "origin_city": load.get("origin_city"),
            "origin_state": load.get("origin_state"),
            "dest_city": load.get("dest_city"),
            "dest_state": load.get("dest_state"),
        })
    return out


def _filter_and_score_for_gap(
    gap: dict[str, Any],
    driver: dict[str, Any],
    truck: dict[str, Any],
    settings: dict[str, Any],
    schedule: list[dict[str, Any]],
    raw_lb: list[dict[str, Any]],
    market_lookup: dict[str, dict[str, Any]],
    now: datetime,
) -> tuple[list[dict[str, Any]], int]:
    """Constrain + score the load board for a single gap. Returns (scored, blocked)."""
    feasible: list[tuple[dict[str, Any], list]] = []
    blocked = 0
    for raw in raw_lb:
        load = load_board_as_load(raw)
        results = check_all_hard_constraints(
            driver, truck, load, settings, DRIVE_TIMES, schedule, now,
        )
        if all(r.passed for r in results):
            feasible.append((load, results))
        else:
            blocked += 1
    if not feasible:
        return [], blocked
    profits = [
        engine_module.pair_net_profit(driver, l, settings, DRIVE_TIMES)
        for l, _ in feasible
    ]
    profit_range = (min(profits), max(profits)) if profits else (0.0, 0.0)
    scored: list[dict[str, Any]] = []
    for load, _ in feasible:
        market = market_lookup.get(str(load["dest_city"]))
        breakdown = score_load(
            driver, truck, load, settings, market, DRIVE_TIMES,
            profit_range=profit_range, schedule=schedule, current_time=now,
        )
        scored.append({"load": load, "scoring": breakdown})
    scored.sort(key=lambda s: s["scoring"]["final_score"], reverse=True)
    return scored, blocked


def _stub_alert_text(alert: dict[str, Any]) -> str:
    """Templated alert paragraph used when Gemini is unavailable."""
    top = alert.get("top_match")
    if not top:
        return (
            f"Driver {alert['driver_name']} has a "
            f"{alert['gap_hours']:.1f}h gap in "
            f"{alert['gap_city']}. No feasible loads on the board for this "
            f"gap right now. Recommendation: {alert['urgency']}."
        )
    load = top["load"]
    scoring = top["scoring"]
    return (
        f"Driver {alert['driver_name']} has a {alert['gap_hours']:.1f}h "
        f"gap in {alert['gap_city']} starting {alert['available_from']}. "
        f"Top match: LB{load['id']} ({load['origin_city']} -> "
        f"{load['dest_city']}, ${load['rate_per_mile']:.2f}/mi, "
        f"final_score {scoring['final_score']:.1f}). "
        f"Action: {alert['urgency']}."
    )


def _build_prompt(alert: dict[str, Any]) -> str:
    """Render the alert payload into a Gemini prompt."""
    top = alert.get("top_match")
    if top:
        top_str = (
            f"Top match: LB{top['load']['id']} "
            f"{top['load']['origin_city']} -> {top['load']['dest_city']}, "
            f"${top['load']['rate']:.0f} ({top['load']['rate_per_mile']:.2f}/mi), "
            f"final_score {top['scoring']['final_score']:.1f}."
        )
    else:
        top_str = "Top match: none feasible right now."
    return (
        f"Driver {alert['driver_name']} ({alert['equipment_type']}) is empty "
        f"in {alert['gap_city']} from {alert['available_from']} for "
        f"{alert['gap_hours']:.1f} hours. {top_str} "
        f"Urgency: {alert['urgency']}. Match count: {alert['match_count']}, "
        f"blocked: {alert['blocked_count']}."
    )


async def _generate_alert_text(alert: dict[str, Any]) -> str:
    """Get Gemini-generated alert paragraph, fall back to stub on failure."""
    response = await call_gemini(
        _build_prompt(alert),
        system=_SYSTEM_PROMPT,
        max_tokens=400, temperature=0.3, response_format="text",
    )
    if response and response.strip():
        return response.strip()
    fallback_warn("schedule_monitor", "gemini returned no text")
    return _stub_alert_text(alert)


def _build_alert_dict(
    gap: dict[str, Any],
    scored: list[dict[str, Any]],
    blocked: int,
    market_for_origin: dict[str, Any] | None,
    now: datetime,
) -> dict[str, Any]:
    """Compose the alert dict for one gap (without alert_text yet)."""
    top_match = scored[0] if scored else None
    return {
        "driver_id": int(gap["driver_id"]),
        "driver_name": str(gap.get("driver_name", "")),
        "equipment_type": str(gap.get("equipment_type", "")),
        "gap_city": str(gap.get("location_city", "")),
        "gap_state": str(gap.get("location_state", "")),
        "available_from": str(gap.get("available_from", "")),
        "available_until": str(gap.get("available_until", "")),
        "gap_hours": float(gap.get("gap_duration_hours", 0.0)),
        "match_count": len(scored),
        "blocked_count": blocked,
        "top_match": top_match,
        "urgency": _classify_urgency(gap, market_for_origin, now),
    }


async def scan() -> list[dict[str, Any]]:
    """Run the full proactive scan; return sorted alerts (most urgent first)."""
    drivers, trucks, loads_by_id, schedule = await _load_state_lookups()
    settings = await fetch_carrier_settings()
    market_lookup = await fetch_market_conditions_by_city()
    raw_lb = [
        dict(r) for r in await execute_query(
            "SELECT * FROM load_board WHERE status = 'available'"
        )
    ]

    now = current_week_monday()
    gaps = engine_module._detect_open_gaps(
        drivers, trucks, schedule, loads_by_id, now,
    )
    if not gaps:
        return []

    real_now = datetime.now()
    alerts: list[dict[str, Any]] = []
    for gap in gaps:
        driver = drivers.get(int(gap["driver_id"]))
        if not driver:
            continue
        truck = trucks.get(int(driver.get("truck_id", -1)), {})
        per_driver_schedule = await _driver_schedule_with_loads_for(
            int(gap["driver_id"]), schedule, loads_by_id,
        )
        scored, blocked = _filter_and_score_for_gap(
            gap, driver, truck, settings, per_driver_schedule, raw_lb,
            market_lookup, now,
        )
        market = market_lookup.get(str(gap.get("location_city", "")))
        alert = _build_alert_dict(gap, scored, blocked, market, real_now)
        alert["alert_text"] = await _generate_alert_text(alert)
        alerts.append(alert)

    alerts.sort(
        key=lambda a: (_URGENCY_RANK.get(a["urgency"], 99), -a["gap_hours"]),
    )
    return alerts
