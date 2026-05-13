"""OR-Tools CP-SAT optimization engine for schedule re-optimization.

Public surface is a single function, :func:`reoptimize_schedule`, that
handles all four disruption types through a uniform pipeline:

1. Apply the disruption to in-memory state copies. Only fields the
   disruption directly changes are mutated; ``current_city`` and
   ``hos_hours_used`` are never rolled forward (the demo treats each
   solve as a fresh "now").
2. Iteratively expand the disrupted set up to 5 hops. Any planned load
   that overlaps a disrupted load on a candidate driver gets pulled in
   so the solver sees the full conflict graph at once.
3. Build a feasibility matrix for every (available_driver,
   disrupted_load) pair. Both feasible and infeasible pairs are kept;
   the latter are surfaced via ``unassigned_loads`` with per-driver
   constraint failures.
4. Solve a CP-SAT model over the feasible pairs only with
   ``random_seed=42`` and ``num_search_workers=1`` so equally-scored
   ties are broken deterministically (Tests 1 and 2 depend on this).
5. Materialize the post-disruption schedule, compute reassignments,
   detect open gaps (>=4h per driver), and collect unassigned loads.

The engine never imports Pydantic; the API layer owns serialization.
Output rows are minimal dicts that the disruption endpoint hydrates
via ``_enrich_schedule_rows``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import perf_counter
from typing import Any, Iterable, Mapping

from ortools.sat.python import cp_model

from backend.optimizer.constraints import (
    ConstraintResult,
    check_all_hard_constraints,
    check_equipment_match,
    check_home_time_deadline,
    check_hos_driving_limit,
    check_hos_rolling_window,
    check_pickup_time_window,
    check_weight_capacity,
)
from backend.optimizer.scoring import score_load


_ASSIGNMENT_BONUS = 50
_SCORE_SCALE = 100
_SOLVE_TIME_LIMIT_S = 10.0
_MAX_CASCADE_HOPS = 5
_MIN_GAP_HOURS = 4.0
_CASCADE_PENALTY_BY_PRIORITY = {"high": 8.0, "medium": 5.0, "low": 2.0}


@dataclass
class _Candidate:
    """One (driver, disrupted_load) pair with full scoring + constraint context."""

    driver_id: int
    load_id: int
    feasible: bool
    final_score: float
    scoring: dict[str, Any]
    constraints: list[ConstraintResult] = field(default_factory=list)


def reoptimize_schedule(
    disruption: Mapping[str, Any],
    drivers: list[Mapping[str, Any]],
    trucks: list[Mapping[str, Any]],
    loads: list[Mapping[str, Any]],
    schedule: list[Mapping[str, Any]],
    carrier_settings: Mapping[str, Any],
    market_conditions: list[Mapping[str, Any]],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    *,
    current_time: datetime,
) -> dict[str, Any]:
    """Run the full re-optimization pipeline for a single disruption.

    Returns a plain dict (no Pydantic) with the optimized schedule,
    reassignments, cascade count, open gaps, unassigned loads,
    constraint report, solve status, and solve time in milliseconds.
    """
    drivers_state = {int(d["id"]): dict(d) for d in drivers}
    trucks_state = {int(t["id"]): dict(t) for t in trucks}
    loads_state = {int(load["id"]): dict(load) for load in loads}
    schedule_state = [dict(s) for s in schedule]
    market_lookup = {str(m["city"]): dict(m) for m in market_conditions}
    schedule_with_loads = _join_schedule_with_loads(schedule_state, loads_state)

    initial_disrupted = _apply_disruption(
        disruption, drivers_state, trucks_state, loads_state, schedule_state,
        schedule_with_loads, carrier_settings, drive_times, current_time,
    )
    schedule_with_loads = _join_schedule_with_loads(schedule_state, loads_state)
    expanded = _expand_disrupted_set(
        initial_disrupted, schedule_state, drivers_state, trucks_state,
        loads_state, carrier_settings, drive_times, int(disruption["driver_id"]),
    )
    schedule_with_loads = _join_schedule_with_loads(schedule_state, loads_state)

    available = _available_drivers(
        drivers_state, trucks_state, int(disruption["driver_id"]),
    )
    candidates = _build_candidates(
        expanded, available, drivers_state, trucks_state, loads_state,
        carrier_settings, market_lookup, schedule_with_loads, drive_times,
        current_time,
    )
    solve_status, assignments, solve_time_ms = _solve_cpsat(
        candidates, expanded, available, carrier_settings, loads_state,
    )
    reassignments = _compute_reassignments(
        schedule_state, assignments, disruption, drivers_state, loads_state,
    )
    optimized = _materialize_schedule(schedule_state, assignments, reassignments)
    cascade_count = max(0, len(expanded) - len(initial_disrupted))
    open_gaps = _detect_open_gaps(
        drivers_state, trucks_state, optimized, loads_state, current_time,
    )
    unassigned = _collect_unassigned_loads(expanded, candidates, assignments)
    report = _format_constraint_report(candidates)
    return {
        "optimized_schedule": optimized,
        "reassignments": reassignments,
        "cascade_count": cascade_count,
        "open_gaps": open_gaps,
        "unassigned_loads": unassigned,
        "constraint_report": report,
        "solve_status": solve_status,
        "solve_time_ms": solve_time_ms,
        "expanded_disrupted_load_ids": sorted(expanded),
        "initial_disrupted_load_ids": sorted(initial_disrupted),
    }


def _apply_disruption(
    disruption: Mapping[str, Any],
    drivers_state: dict[int, dict[str, Any]],
    trucks_state: dict[int, dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    schedule_state: list[dict[str, Any]],
    schedule_with_loads: list[dict[str, Any]],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    current_time: datetime,
) -> set[int]:
    """Mutate state per disruption type; return ids of initially disrupted loads."""
    dtype = str(disruption["disruption_type"])
    driver_id = int(disruption["driver_id"])
    context = dict(disruption.get("context") or {})
    if dtype == "truck_breakdown":
        return _disrupt_truck_breakdown(
            driver_id, drivers_state, trucks_state, schedule_state,
        )
    if dtype == "driver_sick":
        return _disrupt_driver_sick(driver_id, drivers_state, schedule_state)
    if dtype == "home_time_change":
        return _disrupt_home_time_change(
            driver_id, context, drivers_state, loads_state, schedule_state,
            drive_times,
        )
    if dtype == "pickup_reschedule":
        return _disrupt_pickup_reschedule(
            driver_id, context, drivers_state, loads_state, schedule_state,
            schedule_with_loads, carrier_settings, drive_times, current_time,
        )
    raise ValueError(f"Unknown disruption_type: {dtype}")


def _disrupt_truck_breakdown(
    driver_id: int,
    drivers_state: dict[int, dict[str, Any]],
    trucks_state: dict[int, dict[str, Any]],
    schedule_state: list[dict[str, Any]],
) -> set[int]:
    """Mark truck broken; transition all of driver's planned rows -> disrupted."""
    driver = drivers_state[driver_id]
    truck = trucks_state[int(driver["truck_id"])]
    truck["status"] = "breakdown"
    return _disrupt_planned_rows_for_driver(driver_id, schedule_state)


def _disrupt_driver_sick(
    driver_id: int,
    drivers_state: dict[int, dict[str, Any]],
    schedule_state: list[dict[str, Any]],
) -> set[int]:
    """Mark driver sick; transition all of driver's planned rows -> disrupted."""
    drivers_state[driver_id]["status"] = "sick"
    return _disrupt_planned_rows_for_driver(driver_id, schedule_state)


def _disrupt_planned_rows_for_driver(
    driver_id: int, schedule_state: list[dict[str, Any]],
) -> set[int]:
    """Flip every planned schedule row for a driver to disrupted; return load ids."""
    disrupted: set[int] = set()
    for row in schedule_state:
        if int(row["driver_id"]) != driver_id:
            continue
        if str(row.get("status", "")) != "planned":
            continue
        row["status"] = "disrupted"
        disrupted.add(int(row["load_id"]))
    return disrupted


def _disrupt_home_time_change(
    driver_id: int,
    context: dict[str, Any],
    drivers_state: dict[int, dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    schedule_state: list[dict[str, Any]],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> set[int]:
    """Update home_time_deadline; disrupt loads that no longer fit constraint 6."""
    driver = drivers_state[driver_id]
    driver["home_time_deadline"] = context["new_deadline"]
    disrupted: set[int] = set()
    for row in schedule_state:
        if int(row["driver_id"]) != driver_id or row.get("status") != "planned":
            continue
        load = loads_state[int(row["load_id"])]
        result = check_home_time_deadline(driver, load, drive_times)
        if not result.passed:
            row["status"] = "disrupted"
            disrupted.add(int(row["load_id"]))
    return disrupted


def _disrupt_pickup_reschedule(
    driver_id: int,
    context: dict[str, Any],
    drivers_state: dict[int, dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    schedule_state: list[dict[str, Any]],
    schedule_with_loads: list[dict[str, Any]],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    current_time: datetime,
) -> set[int]:
    """Update load.pickup_time; disrupt the row only if constraint 5 now fails."""
    load_id = int(context["load_id"])
    loads_state[load_id]["pickup_time"] = context["new_pickup_time"]
    driver = drivers_state[driver_id]
    load = loads_state[load_id]
    result = check_pickup_time_window(
        driver, load, carrier_settings, drive_times,
        schedule_with_loads, current_time,
    )
    if result.passed:
        return set()
    for row in schedule_state:
        if int(row["load_id"]) == load_id and int(row["driver_id"]) == driver_id:
            if row.get("status") == "planned":
                row["status"] = "disrupted"
                return {load_id}
    return set()


def _expand_disrupted_set(
    initial: set[int],
    schedule_state: list[dict[str, Any]],
    drivers_state: dict[int, dict[str, Any]],
    trucks_state: dict[int, dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    disrupted_driver_id: int,
) -> set[int]:
    """Iteratively pull conflicting planned loads into the disrupted set.

    Each hop scans (available_driver, disrupted_load) pairs that pass
    cascade-eligibility (constraints 1-4 + 6, ignoring time/overlap).
    Any of that driver's currently-planned non-disrupted loads whose
    time window overlaps the disrupted load joins the disrupted set.
    Loop terminates when a hop adds zero loads or the 5-hop cap hits.
    """
    disrupted = set(initial)
    available = _available_drivers(drivers_state, trucks_state, disrupted_driver_id)
    for _ in range(_MAX_CASCADE_HOPS):
        added: set[int] = set()
        for d_id in available:
            driver = drivers_state[d_id]
            truck = trucks_state.get(int(driver["truck_id"]), {})
            for l_id in disrupted:
                load = loads_state[l_id]
                if not _cascade_eligible(driver, truck, load, carrier_settings, drive_times):
                    continue
                for conflict_id in _find_overlapping_planned(
                    d_id, load, schedule_state, loads_state,
                ):
                    if conflict_id not in disrupted:
                        added.add(conflict_id)
        if not added:
            break
        for c_id in added:
            for row in schedule_state:
                if int(row["load_id"]) == c_id and row.get("status") == "planned":
                    row["status"] = "disrupted"
                    break
        disrupted |= added
    return disrupted


def _cascade_eligible(
    driver: Mapping[str, Any],
    truck: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> bool:
    """True if the pair passes structural constraints (HOS, equipment, weight, home).

    Skips constraints 5 (pickup window, schedule-dependent) and 7
    (single assignment, the cascade trigger we are looking for).
    """
    return all([
        check_hos_driving_limit(driver, load, carrier_settings, drive_times).passed,
        check_hos_rolling_window(driver, load, drive_times).passed,
        check_equipment_match(truck, load).passed,
        check_weight_capacity(truck, load).passed,
        check_home_time_deadline(driver, load, drive_times).passed,
    ])


def _find_overlapping_planned(
    driver_id: int,
    load: Mapping[str, Any],
    schedule_state: list[dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
) -> list[int]:
    """Return ids of this driver's planned loads whose window overlaps ``load``."""
    new_pickup = _coerce_dt(load["pickup_time"])
    new_delivery = _coerce_dt(load["delivery_time"])
    overlaps: list[int] = []
    for row in schedule_state:
        if int(row["driver_id"]) != driver_id:
            continue
        if row.get("status") != "planned":
            continue
        existing = loads_state.get(int(row["load_id"]))
        if existing is None:
            continue
        ex_pickup = _coerce_dt(existing["pickup_time"])
        ex_delivery = _coerce_dt(existing["delivery_time"])
        if new_pickup < ex_delivery and ex_pickup < new_delivery:
            overlaps.append(int(row["load_id"]))
    return overlaps


def _available_drivers(
    drivers_state: dict[int, dict[str, Any]],
    trucks_state: dict[int, dict[str, Any]],
    disrupted_driver_id: int,
) -> list[int]:
    """Drivers with status='active' on operational trucks, excluding the disrupted one."""
    out: list[int] = []
    for d_id, driver in drivers_state.items():
        if d_id == disrupted_driver_id:
            continue
        if str(driver.get("status", "")) != "active":
            continue
        truck = trucks_state.get(int(driver.get("truck_id", -1)))
        if truck is None or str(truck.get("status", "")) != "operational":
            continue
        out.append(d_id)
    return sorted(out)


def _build_candidates(
    disrupted_loads: set[int],
    available_drivers: list[int],
    drivers_state: dict[int, dict[str, Any]],
    trucks_state: dict[int, dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    carrier_settings: Mapping[str, Any],
    market_lookup: Mapping[str, Mapping[str, Any]],
    schedule_with_loads: list[dict[str, Any]],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    current_time: datetime,
) -> list[_Candidate]:
    """Score and constraint-check every (driver, disrupted_load) pair."""
    pairs = [(d, l) for d in available_drivers for l in disrupted_loads]
    profits = [
        pair_net_profit(drivers_state[d], loads_state[l], carrier_settings, drive_times)
        for (d, l) in pairs
    ]
    profit_range = (min(profits), max(profits)) if profits else (0.0, 0.0)
    candidates: list[_Candidate] = []
    for (d_id, l_id) in pairs:
        driver = drivers_state[d_id]
        truck = trucks_state.get(int(driver["truck_id"]), {})
        load = loads_state[l_id]
        constraints = check_all_hard_constraints(
            driver, truck, load, carrier_settings, drive_times,
            schedule_with_loads, current_time,
        )
        feasible = all(c.passed for c in constraints)
        market = market_lookup.get(str(load["dest_city"]))
        scoring = score_load(
            driver, truck, load, carrier_settings, market, drive_times,
            profit_range=profit_range,
            schedule=schedule_with_loads, current_time=current_time,
        )
        candidates.append(_Candidate(
            driver_id=d_id, load_id=l_id, feasible=feasible,
            final_score=float(scoring["final_score"]),
            scoring=scoring, constraints=constraints,
        ))
    return candidates


def pair_net_profit(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> float:
    """Net profit for a (driver, load) pair.

    Public so :mod:`backend.main` can compute profit_range across the
    full load_board for the standalone ``/score-load`` endpoint without
    invoking the heavier scoring path twice.
    """
    cpm = float(carrier_settings["cost_per_mile"])
    dh_mult = float(carrier_settings["deadhead_cost_multiplier"])
    dwell_cph = float(carrier_settings["dwell_cost_per_hour"])
    origin = (str(driver["current_city"]), str(driver["current_state"]))
    dest = (str(load["origin_city"]), str(load["origin_state"]))
    if origin == dest:
        deadhead_miles = 0.0
    else:
        route = drive_times.get((origin[0], origin[1], dest[0], dest[1]))
        deadhead_miles = float(route["miles"]) if route else 0.0
    revenue = float(load["rate"])
    deadhead_cost = deadhead_miles * cpm * dh_mult
    loaded_cost = float(load["distance_miles"]) * cpm
    dwell_cost = float(load["estimated_dwell_hours"]) * dwell_cph
    return revenue - deadhead_cost - loaded_cost - dwell_cost


def _solve_cpsat(
    candidates: list[_Candidate],
    disrupted_loads: set[int],
    available_drivers: list[int],
    carrier_settings: Mapping[str, Any],
    loads_state: dict[int, dict[str, Any]],
) -> tuple[str, dict[int, int], int]:
    """Build and solve the CP-SAT model; return (status_str, {load_id: driver_id}, ms)."""
    feasible = [c for c in candidates if c.feasible]
    model = cp_model.CpModel()
    x: dict[tuple[int, int], cp_model.IntVar] = {
        (c.driver_id, c.load_id): model.NewBoolVar(f"x_{c.driver_id}_{c.load_id}")
        for c in feasible
    }
    if x:
        _add_load_uniqueness(model, x, disrupted_loads)
        _add_driver_overlap_exclusions(model, x, loads_state)
        _set_objective(model, x, feasible, available_drivers, carrier_settings,
                       disrupted_loads)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = _SOLVE_TIME_LIMIT_S
    solver.parameters.random_seed = 42
    solver.parameters.num_search_workers = 1
    start = perf_counter()
    status = solver.Solve(model)
    elapsed_ms = int((perf_counter() - start) * 1000)
    assignments: dict[int, int] = {}
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for (d, l), var in x.items():
            if solver.Value(var) == 1:
                assignments[l] = d
    return _solve_status_str(status, assignments, disrupted_loads), assignments, elapsed_ms


def _add_load_uniqueness(
    model: cp_model.CpModel,
    x: dict[tuple[int, int], cp_model.IntVar],
    disrupted_loads: set[int],
) -> None:
    """Each disrupted load gets at most one driver."""
    by_load: dict[int, list[cp_model.IntVar]] = defaultdict(list)
    for (d, l), var in x.items():
        by_load[l].append(var)
    for l_id in disrupted_loads:
        if by_load.get(l_id):
            model.Add(sum(by_load[l_id]) <= 1)


def _add_driver_overlap_exclusions(
    model: cp_model.CpModel,
    x: dict[tuple[int, int], cp_model.IntVar],
    loads_state: dict[int, dict[str, Any]],
) -> None:
    """Per driver, mutually-exclude any pair of candidates whose time windows overlap."""
    by_driver: dict[int, list[int]] = defaultdict(list)
    for (d, l) in x:
        by_driver[d].append(l)
    for d_id, l_list in by_driver.items():
        for i, l1 in enumerate(l_list):
            load1 = loads_state[l1]
            p1 = _coerce_dt(load1["pickup_time"])
            v1 = _coerce_dt(load1["delivery_time"])
            for l2 in l_list[i + 1:]:
                load2 = loads_state[l2]
                p2 = _coerce_dt(load2["pickup_time"])
                v2 = _coerce_dt(load2["delivery_time"])
                if p1 < v2 and p2 < v1:
                    model.Add(x[(d_id, l1)] + x[(d_id, l2)] <= 1)


def _set_objective(
    model: cp_model.CpModel,
    x: dict[tuple[int, int], cp_model.IntVar],
    feasible: list[_Candidate],
    available_drivers: list[int],
    carrier_settings: Mapping[str, Any],
    disrupted_loads: set[int],
) -> None:
    """Maximize: sum(score*x) + ASSIGNMENT_BONUS*sum(x) - fairness*max_loads_per_driver.

    Cascade penalty (per the plan) is constant once expansion has run,
    so it's reported on the result but not added here -- it would not
    influence solver choice. Fairness is approximated by penalizing the
    most-loaded driver (a CP-SAT-friendly proxy for load-count variance).
    """
    bonus_int = _ASSIGNMENT_BONUS * _SCORE_SCALE
    fairness_int = int(
        float(carrier_settings["mile_fairness_weight"]) * 100 * _SCORE_SCALE
    )
    score_terms = [
        int(max(c.final_score, 0.0) * _SCORE_SCALE) * x[(c.driver_id, c.load_id)]
        for c in feasible
    ]
    by_driver: dict[int, list[cp_model.IntVar]] = defaultdict(list)
    for (d, l), var in x.items():
        by_driver[d].append(var)
    counts: list[cp_model.IntVar] = []
    for d_id in available_drivers:
        d_vars = by_driver.get(d_id, [])
        if not d_vars:
            continue
        c_var = model.NewIntVar(0, len(d_vars), f"count_{d_id}")
        model.Add(c_var == sum(d_vars))
        counts.append(c_var)
    max_count = model.NewIntVar(0, max(1, len(disrupted_loads)), "max_loads_pd")
    if counts:
        model.AddMaxEquality(max_count, counts)
    else:
        model.Add(max_count == 0)
    model.Maximize(
        sum(score_terms) + bonus_int * sum(x.values()) - fairness_int * max_count
    )


def _solve_status_str(
    or_status: int, assignments: dict[int, int], disrupted_loads: set[int],
) -> str:
    """Map OR-Tools status + partial coverage rule to engine status string."""
    if disrupted_loads and not assignments:
        return "infeasible"
    if or_status == cp_model.OPTIMAL:
        return "optimal"
    if or_status == cp_model.FEASIBLE:
        return "feasible"
    return "feasible" if assignments else "infeasible"


def _compute_reassignments(
    schedule_state: list[dict[str, Any]],
    assignments: dict[int, int],
    disruption: Mapping[str, Any],
    drivers_state: dict[int, dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build reassignment entries for every disrupted load that got placed."""
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in schedule_state:
        if str(row.get("status", "")) != "disrupted":
            continue
        load_id = int(row["load_id"])
        if load_id in seen or load_id not in assignments:
            continue
        seen.add(load_id)
        out.append({
            "load_id": load_id,
            "original_driver_id": int(row["driver_id"]),
            "new_driver_id": int(assignments[load_id]),
            "reason": _reassignment_reason(
                disruption, drivers_state, loads_state, load_id,
            ),
        })
    return out


def _reassignment_reason(
    disruption: Mapping[str, Any],
    drivers_state: dict[int, dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    load_id: int,
) -> str:
    """Deterministic, human-readable reassignment reason string."""
    dtype = str(disruption["disruption_type"])
    driver = drivers_state.get(int(disruption["driver_id"]), {})
    name = str(driver.get("name", ""))
    if dtype == "truck_breakdown":
        return f"truck_breakdown for driver {name}"
    if dtype == "driver_sick":
        return f"driver_sick for driver {name}"
    if dtype == "home_time_change":
        deadline = str(driver.get("home_time_deadline", ""))
        return f"home_time_change driver {name} deadline -> {deadline}"
    if dtype == "pickup_reschedule":
        new_pickup = str(loads_state.get(load_id, {}).get("pickup_time", ""))
        return f"pickup_reschedule for load {load_id} -> {new_pickup}"
    return f"{dtype} for driver {name}"


def _materialize_schedule(
    schedule_state: list[dict[str, Any]],
    assignments: dict[int, int],
    reassignments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build the post-optimization schedule list (lightweight rows)."""
    new_assigned_at = datetime.now().isoformat(timespec="seconds")
    reassign_by_load = {int(r["load_id"]): r for r in reassignments}
    out: list[dict[str, Any]] = []
    for row in schedule_state:
        load_id = int(row["load_id"])
        is_disrupted = str(row.get("status", "")) == "disrupted"
        if is_disrupted and load_id in assignments:
            updated = dict(row)
            updated["status"] = "reassigned"
            out.append(updated)
            r = reassign_by_load[load_id]
            out.append({
                "id": None,
                "driver_id": int(r["new_driver_id"]),
                "load_id": load_id,
                "status": "planned",
                "assigned_at": new_assigned_at,
                "completed_at": None,
                "original_driver_id": int(r["original_driver_id"]),
                "reassignment_reason": str(r["reason"]),
            })
        else:
            out.append(dict(row))
    return out


def _detect_open_gaps(
    drivers_state: dict[int, dict[str, Any]],
    trucks_state: dict[int, dict[str, Any]],
    optimized_schedule: list[dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    current_time: datetime,
) -> list[dict[str, Any]]:
    """Return per-driver gaps >= 4h between planned/active loads."""
    by_driver: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in optimized_schedule:
        if str(row.get("status", "")) in ("disrupted", "reassigned", "completed"):
            continue
        by_driver[int(row["driver_id"])].append(row)
    gaps: list[dict[str, Any]] = []
    for d_id, driver in drivers_state.items():
        gaps.extend(_driver_gaps(
            d_id, driver, trucks_state, by_driver.get(d_id, []),
            loads_state, current_time,
        ))
    return gaps


def _driver_gaps(
    d_id: int,
    driver: Mapping[str, Any],
    trucks_state: dict[int, dict[str, Any]],
    rows: list[dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
    current_time: datetime,
) -> list[dict[str, Any]]:
    """Compute gaps for a single driver across their post-optimization loads."""
    truck = trucks_state.get(int(driver.get("truck_id", -1)), {})
    equipment = str(truck.get("equipment_type", "dry_van"))
    sorted_rows = sorted(
        rows,
        key=lambda r: _coerce_dt(loads_state[int(r["load_id"])]["pickup_time"]),
    )
    deadline = _coerce_dt(driver["home_time_deadline"])
    prev_time = current_time
    prev_city = (str(driver["current_city"]), str(driver["current_state"]))
    out: list[dict[str, Any]] = []
    for row in sorted_rows:
        load = loads_state[int(row["load_id"])]
        pickup = _coerce_dt(load["pickup_time"])
        gap_h = (pickup - prev_time).total_seconds() / 3600.0
        if gap_h >= _MIN_GAP_HOURS:
            out.append(_gap_entry(d_id, driver, equipment, prev_time, pickup, prev_city))
        prev_time = _coerce_dt(load["delivery_time"])
        prev_city = (str(load["dest_city"]), str(load["dest_state"]))
    trail_h = (deadline - prev_time).total_seconds() / 3600.0
    if trail_h >= _MIN_GAP_HOURS:
        out.append(_gap_entry(d_id, driver, equipment, prev_time, deadline, prev_city))
    return out


def _gap_entry(
    d_id: int,
    driver: Mapping[str, Any],
    equipment: str,
    start: datetime,
    end: datetime,
    location: tuple[str, str],
) -> dict[str, Any]:
    """Construct a single open-gap dict."""
    return {
        "driver_id": d_id,
        "driver_name": str(driver["name"]),
        "location_city": location[0],
        "location_state": location[1],
        "equipment_type": equipment,
        "available_from": start.isoformat(timespec="seconds"),
        "available_until": end.isoformat(timespec="seconds"),
        "gap_duration_hours": round((end - start).total_seconds() / 3600.0, 2),
    }


def _collect_unassigned_loads(
    expanded_disrupted: set[int],
    candidates: list[_Candidate],
    assignments: dict[int, int],
) -> list[dict[str, Any]]:
    """For every disrupted load with no assignment, list per-driver constraint failures."""
    by_load: dict[int, list[_Candidate]] = defaultdict(list)
    for c in candidates:
        by_load[c.load_id].append(c)
    out: list[dict[str, Any]] = []
    for l_id in sorted(expanded_disrupted):
        if l_id in assignments:
            continue
        c_list = by_load.get(l_id, [])
        attempted = sorted({c.driver_id for c in c_list})
        failures: dict[int, list[ConstraintResult]] = {}
        for c in c_list:
            failed = [r for r in c.constraints if not r.passed]
            if failed:
                failures[c.driver_id] = failed
        out.append({
            "load_id": l_id,
            "attempted_driver_ids": attempted,
            "constraint_failures_by_driver": failures,
        })
    return out


def _format_constraint_report(
    candidates: list[_Candidate],
) -> list[ConstraintResult]:
    """Flatten every candidate's constraint results into a single audit list."""
    out: list[ConstraintResult] = []
    for c in candidates:
        out.extend(c.constraints)
    return out


def _join_schedule_with_loads(
    schedule_state: list[dict[str, Any]],
    loads_state: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge each schedule row with its matching load fields for constraint checks."""
    joined: list[dict[str, Any]] = []
    for row in schedule_state:
        load = loads_state.get(int(row["load_id"]))
        if load is None:
            continue
        joined.append({
            "schedule_id": row.get("id"),
            "driver_id": int(row["driver_id"]),
            "load_id": int(row["load_id"]),
            "status": str(row.get("status", "")),
            "pickup_time": load["pickup_time"],
            "delivery_time": load["delivery_time"],
            "origin_city": load["origin_city"],
            "origin_state": load["origin_state"],
            "dest_city": load["dest_city"],
            "dest_state": load["dest_state"],
        })
    return joined


def _coerce_dt(value: Any) -> datetime:
    """Accept ISO-8601 strings or datetime objects from sqlite rows."""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))
