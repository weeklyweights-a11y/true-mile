"""Hard constraint checks for the optimization engine.

Each check returns a :class:`ConstraintResult` carrying a
human-readable explanation, suitable both for solver feasibility
filtering AND for direct rendering in the dispatcher UI when an
assignment fails. The ``constraint_name`` strings match the spec
wording exactly so they can be reused as the API's
:class:`backend.models.ConstraintCheckResult.constraint_name`.

Federal HOS limits come from :mod:`backend.config`; everything else
(buffers, capacity policy) flows from the ``carrier_settings`` row
the caller supplies. ``driver_available_at`` is reused from
:mod:`backend.optimizer.scoring` so scoring and constraints agree on
what "ready for the next load" means.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from backend.config import MAX_DRIVING_HOURS, ROLLING_WINDOW_HOURS
from backend.optimizer.scoring import driver_available_at


HOS_DRIVING_LIMIT = "HOS Driving Limit"
HOS_ROLLING_WINDOW = "HOS Rolling Window"
EQUIPMENT_MATCH = "Equipment Match"
WEIGHT_CAPACITY = "Weight Capacity"
PICKUP_TIME_WINDOW = "Pickup Time Window"
HOME_TIME_DEADLINE = "Home Time Deadline"
SINGLE_ASSIGNMENT = "Single Assignment"


@dataclass(frozen=True)
class ConstraintResult:
    """Outcome of a single hard-constraint check."""

    passed: bool
    constraint_name: str
    explanation: str


def check_hos_driving_limit(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> ConstraintResult:
    """Driver must have enough HOS hours for deadhead + loaded drive."""
    deadhead_hours, loaded_hours, missing = _required_hours(driver, load, drive_times)
    if missing is not None:
        return ConstraintResult(False, HOS_DRIVING_LIMIT, missing)
    used = float(driver["hos_hours_used"])
    buffer_hrs = float(carrier_settings["hos_buffer_hours"])
    available = max(0.0, MAX_DRIVING_HOURS - used - buffer_hrs)
    required = deadhead_hours + loaded_hours
    if required <= available:
        return ConstraintResult(
            True, HOS_DRIVING_LIMIT,
            f"Driver has {available:.1f}h available; load requires "
            f"{required:.1f}h (deadhead {deadhead_hours:.1f}h + "
            f"loaded {loaded_hours:.1f}h).",
        )
    deficit = required - available
    return ConstraintResult(
        False, HOS_DRIVING_LIMIT,
        f"Driver has {available:.1f} hours remaining ({used:.1f} used, "
        f"{buffer_hrs:.1f} buffer). Load requires {required:.1f} hours "
        f"({deadhead_hours:.1f} deadhead + {loaded_hours:.1f} loaded). "
        f"Deficit: {deficit:.1f} hours.",
    )


def check_hos_rolling_window(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> ConstraintResult:
    """``hos_hours_rolling + total_hours <= ROLLING_WINDOW_HOURS`` (70)."""
    deadhead_hours, loaded_hours, missing = _required_hours(driver, load, drive_times)
    if missing is not None:
        return ConstraintResult(False, HOS_ROLLING_WINDOW, missing)
    rolling = float(driver["hos_hours_rolling"])
    total = deadhead_hours + loaded_hours
    projected = rolling + total
    if projected <= ROLLING_WINDOW_HOURS:
        return ConstraintResult(
            True, HOS_ROLLING_WINDOW,
            f"Rolling 8-day total {rolling:.1f}h + load {total:.1f}h = "
            f"{projected:.1f}h (<= {ROLLING_WINDOW_HOURS}h limit).",
        )
    return ConstraintResult(
        False, HOS_ROLLING_WINDOW,
        f"Rolling 8-day window at {rolling:.1f}h; load adds {total:.1f}h "
        f"-> {projected:.1f}h, exceeds {ROLLING_WINDOW_HOURS}h limit.",
    )


def check_equipment_match(
    truck: Mapping[str, Any], load: Mapping[str, Any]
) -> ConstraintResult:
    """Truck's equipment_type must match load's equipment_required exactly."""
    truck_eq = str(truck["equipment_type"])
    load_eq = str(load["equipment_required"])
    if truck_eq == load_eq:
        return ConstraintResult(
            True, EQUIPMENT_MATCH,
            f"Truck equipment '{truck_eq}' matches load requirement.",
        )
    return ConstraintResult(
        False, EQUIPMENT_MATCH,
        f"Load requires {load_eq}, driver's truck is {truck_eq}.",
    )


def check_weight_capacity(
    truck: Mapping[str, Any], load: Mapping[str, Any]
) -> ConstraintResult:
    """Load weight must fit truck capacity."""
    load_w = int(load["weight_lbs"])
    cap = int(truck["max_weight_lbs"])
    if load_w <= cap:
        return ConstraintResult(
            True, WEIGHT_CAPACITY,
            f"Load {load_w} lbs <= truck capacity {cap} lbs.",
        )
    return ConstraintResult(
        False, WEIGHT_CAPACITY,
        f"Load weighs {load_w} lbs, truck capacity is {cap} lbs. "
        f"Over by {load_w - cap} lbs.",
    )


def check_pickup_time_window(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    schedule: Iterable[Mapping[str, Any]],
    current_time: datetime,
) -> ConstraintResult:
    """Driver must reach pickup by ``pickup_window_end`` (or ``pickup_time``)."""
    deadhead = _route(driver, load, drive_times)
    if deadhead is None:
        return ConstraintResult(
            False, PICKUP_TIME_WINDOW,
            f"no modeled route from {driver['current_city']} to "
            f"{load['origin_city']}",
        )
    deadhead_hours = float(deadhead["hours"])
    pickup_deadline = _pickup_deadline(load)
    rest_buffer = float(carrier_settings["rest_buffer_hours"])
    available = driver_available_at(
        driver, schedule, current_time,
        rest_buffer_hours=rest_buffer, before=pickup_deadline,
    )
    earliest_arrival = available + timedelta(hours=deadhead_hours)
    detail = (
        f"Driver in {driver['current_city']}, drive time to "
        f"{load['origin_city']} is {deadhead_hours:.1f}h. "
        f"Earliest arrival: {earliest_arrival.isoformat(timespec='minutes')}. "
        f"Pickup window closes: {pickup_deadline.isoformat(timespec='minutes')}."
    )
    return ConstraintResult(
        earliest_arrival <= pickup_deadline, PICKUP_TIME_WINDOW, detail,
    )


def check_home_time_deadline(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> ConstraintResult:
    """Driver must reach home before their ``home_time_deadline``."""
    delivery = _coerce_dt(load["delivery_time"])
    home_deadline = _coerce_dt(driver["home_time_deadline"])
    dest = (str(load["dest_city"]), str(load["dest_state"]))
    home = (str(driver["home_city"]), str(driver["home_state"]))
    if dest == home:
        drive_home_hours = 0.0
    else:
        route = drive_times.get((dest[0], dest[1], home[0], home[1]))
        if route is None:
            return ConstraintResult(
                False, HOME_TIME_DEADLINE,
                f"no modeled route from {dest[0]} to home {home[0]}",
            )
        drive_home_hours = float(route["hours"])
    arrival_home = delivery + timedelta(hours=drive_home_hours)
    detail = (
        f"Delivery at {dest[0]} on {delivery.isoformat(timespec='minutes')}. "
        f"Drive home to {home[0]} takes {drive_home_hours:.1f}h. "
        f"Arrival home: {arrival_home.isoformat(timespec='minutes')}. "
        f"Deadline: {home_deadline.isoformat(timespec='minutes')}."
    )
    return ConstraintResult(
        arrival_home <= home_deadline, HOME_TIME_DEADLINE, detail,
    )


def check_single_assignment(
    driver: Mapping[str, Any],
    existing_schedule: Iterable[Mapping[str, Any]],
    load: Mapping[str, Any],
) -> ConstraintResult:
    """No overlap with any non-disrupted existing assignment for ``driver``."""
    new_pickup = _coerce_dt(load["pickup_time"])
    new_delivery = _coerce_dt(load["delivery_time"])
    driver_id = int(driver["id"])
    new_load_id = int(load.get("id", -1))
    for row in existing_schedule:
        if int(row.get("driver_id", -1)) != driver_id:
            continue
        if str(row.get("status", "")) in ("disrupted", "completed", "reassigned"):
            continue
        if int(row.get("load_id", -2)) == new_load_id:
            continue
        ex_pickup = _coerce_dt(row["pickup_time"])
        ex_delivery = _coerce_dt(row["delivery_time"])
        if new_pickup < ex_delivery and ex_pickup < new_delivery:
            return ConstraintResult(
                False, SINGLE_ASSIGNMENT,
                f"Driver already assigned to Load {row['load_id']} "
                f"({row.get('origin_city','?')}-{row.get('dest_city','?')}) "
                f"from {ex_pickup.isoformat(timespec='minutes')} to "
                f"{ex_delivery.isoformat(timespec='minutes')}, which "
                f"overlaps with proposed pickup at "
                f"{new_pickup.isoformat(timespec='minutes')}.",
            )
    return ConstraintResult(
        True, SINGLE_ASSIGNMENT,
        f"No conflicting assignment for driver {driver_id} in "
        f"[{new_pickup.isoformat(timespec='minutes')}, "
        f"{new_delivery.isoformat(timespec='minutes')}].",
    )


def check_all_hard_constraints(
    driver: Mapping[str, Any],
    truck: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    existing_schedule: Iterable[Mapping[str, Any]],
    current_time: datetime,
) -> list[ConstraintResult]:
    """Run all 7 hard-constraint checks and return their results in spec order."""
    schedule_list = list(existing_schedule)
    return [
        check_hos_driving_limit(driver, load, carrier_settings, drive_times),
        check_hos_rolling_window(driver, load, drive_times),
        check_equipment_match(truck, load),
        check_weight_capacity(truck, load),
        check_pickup_time_window(
            driver, load, carrier_settings, drive_times,
            schedule_list, current_time,
        ),
        check_home_time_deadline(driver, load, drive_times),
        check_single_assignment(driver, schedule_list, load),
    ]


def is_feasible(
    driver: Mapping[str, Any],
    truck: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    existing_schedule: Iterable[Mapping[str, Any]],
    current_time: datetime,
) -> bool:
    """Return True iff every hard constraint passes for this pair."""
    results = check_all_hard_constraints(
        driver, truck, load, carrier_settings,
        drive_times, existing_schedule, current_time,
    )
    return all(r.passed for r in results)


def _route(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Lookup deadhead route from driver location to load origin."""
    origin = (str(driver["current_city"]), str(driver["current_state"]))
    dest = (str(load["origin_city"]), str(load["origin_state"]))
    if origin == dest:
        return {"hours": 0.0, "miles": 0}
    return drive_times.get((origin[0], origin[1], dest[0], dest[1]))


def _loaded_hours(
    load: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> float | None:
    """Lookup loaded leg hours; ``None`` if the route is not modeled."""
    origin = (str(load["origin_city"]), str(load["origin_state"]))
    dest = (str(load["dest_city"]), str(load["dest_state"]))
    if origin == dest:
        return 0.0
    route = drive_times.get((origin[0], origin[1], dest[0], dest[1]))
    return float(route["hours"]) if route else None


def _required_hours(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> tuple[float, float, str | None]:
    """Return ``(deadhead_hours, loaded_hours, missing_message_or_None)``."""
    deadhead = _route(driver, load, drive_times)
    if deadhead is None:
        return (0.0, 0.0,
                f"no modeled route from {driver['current_city']} to "
                f"{load['origin_city']}")
    loaded = _loaded_hours(load, drive_times)
    if loaded is None:
        return (0.0, 0.0,
                f"no modeled route from {load['origin_city']} to "
                f"{load['dest_city']}")
    return (float(deadhead["hours"]), loaded, None)


def _pickup_deadline(load: Mapping[str, Any]) -> datetime:
    """``pickup_window_end`` for load_board rows; ``pickup_time`` for scheduled."""
    end = load.get("pickup_window_end")
    if end is not None:
        return _coerce_dt(end)
    return _coerce_dt(load["pickup_time"])


def _coerce_dt(value: Any) -> datetime:
    """Accept ISO-8601 strings or datetime objects from sqlite rows."""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))
