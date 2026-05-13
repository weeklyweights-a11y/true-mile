"""G4 — Cascade Impact Check guardrail.

Runs at two points in the pipeline:

1. **Post-scoring** (inside ``_post_scoring_guardrails_node``) — given the
   load_scout's selected load and the receiving driver's full schedule,
   asks: "if this driver takes this new load, can their REMAINING loads
   (everything scheduled AFTER the new load's delivery) still be served?"
2. **Engine reassignments** (inside ``apply_disruption_node``) — for every
   row in ``result["reassignments"]``, asks the same question against the
   new_driver's schedule.

For each remaining downstream load, three checks run:

* Pickup feasibility: ``new_load.delivery_time + drive_time +
  rest_buffer_hours <= next.pickup_time``.
* Home time: ``final_delivery + drive_to_home <= home_time_deadline``.
* HOS aggregate: ``hos_hours_rolling + sum(loaded_hours_remaining) <=
  ROLLING_WINDOW_HOURS``.

When ``conflict_count >= 3`` the result enters ``severity='major'`` and an
``alternative_suggestion`` is built by scanning every other active driver
(operational truck) and picking the one whose own remaining schedule has
the FEWEST conflicts if the load were reassigned to them. Chen has no
schedule rows in seed, so he is the natural fallback in the major case.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from backend.config import ROLLING_WINDOW_HOURS
from backend.guardrails import GuardrailResult


def check_cascade_impact(
    driver_id: int,
    new_load: Mapping[str, Any],
    settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    all_drivers: Iterable[Mapping[str, Any]],
    all_trucks: Iterable[Mapping[str, Any]],
    schedule: Iterable[Mapping[str, Any]],
    current_time: datetime,
) -> GuardrailResult:
    """Quantify downstream conflicts on the receiving driver + suggest backup.

    ``schedule`` MUST be schedule rows joined with their loads' fields
    (``pickup_time``, ``delivery_time``, ``origin_city``, ``origin_state``,
    ``dest_city``, ``dest_state``, ``distance_miles``, ``status``,
    ``driver_id``) — the same shape used by the optimizer's
    ``driver_available_at``. The function only consults rows where
    ``status in {'planned', 'active'}``.
    """
    drivers_list = list(all_drivers)
    trucks_list = list(all_trucks)
    schedule_list = list(schedule)

    receiving = _find_driver(drivers_list, driver_id)
    if receiving is None:
        return GuardrailResult(
            name="cascade_impact",
            passed=True,
            severity="none",
            message=f"Driver {driver_id} not found; no cascade check.",
            details={"driver_id": driver_id},
            conflict_count=0,
            conflicts=[],
            alternative_suggestion=None,
        )

    rest_buffer = float(settings.get("rest_buffer_hours", 2.0))
    conflicts = _conflicts_for_driver(
        receiving, new_load, schedule_list, drive_times, rest_buffer,
    )
    severity = _severity_for(len(conflicts))

    alternative = None
    if severity == "major":
        alternative = _find_alternative(
            receiving, new_load, drivers_list, trucks_list, schedule_list,
            drive_times, rest_buffer,
        )

    name = str(receiving.get("name", f"driver {driver_id}"))
    if not conflicts:
        message = (
            f"Reassignment of Load LB{int(new_load.get('id', 0))} to Driver "
            f"{name} creates 0 downstream conflicts. All remaining pickups, "
            f"home time, and HOS are satisfied."
        )
    else:
        message = (
            f"Reassignment to Driver {name} creates {len(conflicts)} "
            f"downstream conflict(s): " + "; ".join(conflicts)
        )
        if alternative:
            message += (
                f". Recommend considering Driver {alternative['driver_name']} "
                f"instead ({alternative['conflict_count']} conflicts based "
                f"on their schedule)."
            )

    return GuardrailResult(
        name="cascade_impact",
        passed=len(conflicts) == 0,
        severity=severity,
        message=message,
        details={
            "driver_id": driver_id,
            "new_load_id": int(new_load.get("id", 0)),
        },
        conflict_count=len(conflicts),
        conflicts=conflicts,
        alternative_suggestion=alternative,
    )


def _find_driver(
    drivers: list[Mapping[str, Any]], driver_id: int,
) -> Mapping[str, Any] | None:
    """First driver whose id matches; ``None`` if missing."""
    for d in drivers:
        if int(d.get("id", -1)) == driver_id:
            return d
    return None


def _severity_for(conflict_count: int) -> str:
    """Spec mapping: 0 -> none, 1-2 -> minor, 3+ -> major."""
    if conflict_count == 0:
        return "none"
    if conflict_count <= 2:
        return "minor"
    return "major"


def _downstream_rows(
    driver_id: int,
    schedule: list[Mapping[str, Any]],
    new_load: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    """Schedule rows for ``driver_id`` whose pickup is AFTER the new load's delivery."""
    new_delivery = _coerce_dt(new_load.get("delivery_time"))
    out: list[Mapping[str, Any]] = []
    for row in schedule:
        if int(row.get("driver_id", -1)) != driver_id:
            continue
        if str(row.get("status", "")) not in ("planned", "active"):
            continue
        pickup = _coerce_dt(row.get("pickup_time"))
        if pickup is None:
            continue
        if new_delivery is None or pickup >= new_delivery:
            out.append(row)
    out.sort(key=lambda r: _coerce_dt(r.get("pickup_time")) or datetime.max)
    return out


def _conflicts_for_driver(
    driver: Mapping[str, Any],
    new_load: Mapping[str, Any],
    schedule: list[Mapping[str, Any]],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    rest_buffer_hours: float,
) -> list[str]:
    """Return human-readable conflict strings for the receiving driver."""
    driver_id = int(driver.get("id", 0))
    downstream = _downstream_rows(driver_id, schedule, new_load)
    new_delivery = _coerce_dt(new_load.get("delivery_time"))
    new_dest = (
        str(new_load.get("dest_city", "")),
        str(new_load.get("dest_state", "")),
    )
    conflicts: list[str] = []

    if downstream and new_delivery is not None:
        first = downstream[0]
        first_pickup = _coerce_dt(first.get("pickup_time"))
        first_origin = (
            str(first.get("origin_city", "")),
            str(first.get("origin_state", "")),
        )
        drive_h = _drive_hours(drive_times, new_dest, first_origin)
        if first_pickup is not None and drive_h is not None:
            earliest = (
                new_delivery
                + timedelta(hours=drive_h + rest_buffer_hours)
            )
            if earliest > first_pickup:
                late_minutes = int(
                    (earliest - first_pickup).total_seconds() / 60.0
                )
                conflicts.append(
                    f"Driver would arrive at {first_origin[0]} pickup at "
                    f"{earliest.isoformat(timespec='minutes')}, "
                    f"{late_minutes} minutes late"
                )

    deadline = _coerce_dt(driver.get("home_time_deadline"))
    if deadline is not None:
        final_delivery, final_dest = _final_delivery(downstream)
        candidate_delivery = (
            final_delivery if final_delivery is not None else new_delivery
        )
        candidate_dest = final_dest if final_dest is not None else new_dest
        home = (
            str(driver.get("home_city", "")),
            str(driver.get("home_state", "")),
        )
        if candidate_delivery is not None:
            drive_home = _drive_hours(drive_times, candidate_dest, home)
            if drive_home is None and candidate_dest != home:
                conflicts.append(
                    f"Cannot evaluate drive home from "
                    f"{candidate_dest[0]} to {home[0]} (route not modeled)"
                )
            else:
                arrival_home = candidate_delivery + timedelta(
                    hours=drive_home or 0.0
                )
                if arrival_home > deadline:
                    conflicts.append(
                        f"Driver would arrive home at "
                        f"{arrival_home.isoformat(timespec='minutes')}, "
                        f"after deadline "
                        f"{deadline.isoformat(timespec='minutes')}"
                    )

    rolling = float(driver.get("hos_hours_rolling", 0.0))
    new_loaded_h = _drive_hours(
        drive_times,
        (str(new_load.get("origin_city", "")),
         str(new_load.get("origin_state", ""))),
        new_dest,
    ) or 0.0
    remaining_loaded_h = sum(
        _drive_hours(
            drive_times,
            (str(r.get("origin_city", "")), str(r.get("origin_state", ""))),
            (str(r.get("dest_city", "")), str(r.get("dest_state", ""))),
        ) or 0.0
        for r in downstream
    )
    projected = rolling + new_loaded_h + remaining_loaded_h
    if projected > ROLLING_WINDOW_HOURS:
        conflicts.append(
            f"HOS rolling 8-day window would reach {projected:.1f}h "
            f"(>{ROLLING_WINDOW_HOURS}h limit) after new load + remaining "
            f"{len(downstream)} loads"
        )

    return conflicts


def _final_delivery(
    downstream: list[Mapping[str, Any]],
) -> tuple[datetime | None, tuple[str, str] | None]:
    """Last delivery_time + city/state for a sorted downstream list."""
    if not downstream:
        return None, None
    last = downstream[-1]
    delivery = _coerce_dt(last.get("delivery_time"))
    dest = (str(last.get("dest_city", "")), str(last.get("dest_state", "")))
    return delivery, dest


def _drive_hours(
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    origin: tuple[str, str],
    dest: tuple[str, str],
) -> float | None:
    """Drive hours from origin to dest; 0 for same city; ``None`` if unmodeled."""
    if origin == dest:
        return 0.0
    if not all(origin) or not all(dest):
        return None
    entry = drive_times.get((origin[0], origin[1], dest[0], dest[1]))
    if entry is None:
        return None
    return float(entry["hours"])


def _find_alternative(
    receiving: Mapping[str, Any],
    new_load: Mapping[str, Any],
    drivers: list[Mapping[str, Any]],
    trucks: list[Mapping[str, Any]],
    schedule: list[Mapping[str, Any]],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    rest_buffer_hours: float,
) -> dict[str, Any] | None:
    """Scan other active drivers; pick the one with FEWEST conflicts."""
    trucks_by_id = {int(t.get("id", -1)): t for t in trucks}
    candidates: list[tuple[int, Mapping[str, Any], int]] = []
    receiving_id = int(receiving.get("id", -1))
    for d in drivers:
        if int(d.get("id", -1)) == receiving_id:
            continue
        if str(d.get("status", "active")) != "active":
            continue
        truck = trucks_by_id.get(int(d.get("truck_id", -1)), {})
        if str(truck.get("status", "operational")) != "operational":
            continue
        if str(truck.get("equipment_type", "")) != str(
            new_load.get("equipment_required", "")
        ):
            continue
        conflicts = _conflicts_for_driver(
            d, new_load, schedule, drive_times, rest_buffer_hours,
        )
        candidates.append((len(conflicts), d, len(conflicts)))
    if not candidates:
        return None
    candidates.sort(key=lambda t: t[0])
    best_count, best_driver, _ = candidates[0]
    return {
        "driver_id": int(best_driver.get("id", 0)),
        "driver_name": str(best_driver.get("name", "")),
        "conflict_count": best_count,
    }


def _coerce_dt(value: Any) -> datetime | None:
    """Accept ISO-8601 strings or datetime objects from sqlite rows."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None
