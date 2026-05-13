"""Cycle profit scoring for driver-load pairings.

Pure functions; no I/O. Every operational input -- costs, weights,
thresholds -- arrives via the ``carrier_settings`` mapping, so changing
that table at runtime immediately changes scoring output (the
no-hardcoding rule from .cursorrules). Federal HOS limits live in
:mod:`backend.config` and are not consulted here; scoring measures
economics and dispatcher policy, not legality.

Public entry points:
    - :func:`score_load` -- single (driver, load) breakdown.
    - :func:`score_multiple_loads` -- batch scoring with shared profit range.
    - :func:`driver_available_at` -- shared with :mod:`backend.optimizer.constraints`.
    - :func:`profit_percentile` -- 0-100 percentile with div-by-zero fallback.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping


def driver_available_at(
    driver: Mapping[str, Any],
    schedule_with_loads: Iterable[Mapping[str, Any]],
    current_time: datetime,
    rest_buffer_hours: float = 0.0,
    *,
    before: datetime | None = None,
) -> datetime:
    """Return when ``driver`` is next ready to begin a load.

    ``schedule_with_loads`` must be an iterable of dicts that already
    join schedule rows with their matching load (each row must expose
    ``driver_id``, ``status``, and ``delivery_time``). The latest
    planned/active delivery_time gets ``rest_buffer_hours`` added; if
    the driver has no qualifying prior load, ``current_time`` is
    returned (the spec's "if driver just completed a load" rule).

    ``before`` optionally filters to deliveries strictly earlier than
    that instant -- used when inserting a new candidate so we only
    consider loads that finish before its pickup.
    """
    last_delivery = _latest_relevant_delivery(driver, schedule_with_loads, before)
    if last_delivery is None:
        return current_time
    return last_delivery + timedelta(hours=rest_buffer_hours)


def profit_percentile(
    net_profit: float, profit_range: tuple[float, float]
) -> float:
    """Map ``net_profit`` to a 0-100 percentile across ``profit_range``.

    Returns 50.0 (midpoint) when min == max so a single-load comparison
    set or a tied candidate field still produces a usable score -- the
    standard "no spread, no signal" fallback.
    """
    min_p, max_p = profit_range
    if max_p <= min_p:
        return 50.0
    raw = (net_profit - min_p) / (max_p - min_p) * 100.0
    return max(0.0, min(100.0, raw))


def score_load(
    driver: Mapping[str, Any],
    truck: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    market_for_dest: Mapping[str, Any] | None,
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    profit_range: tuple[float, float] | None = None,
    *,
    schedule: Iterable[Mapping[str, Any]] | None = None,
    current_time: datetime | None = None,
) -> dict[str, Any]:
    """Compute the full cycle profit scoring breakdown for a driver-load pair.

    ``truck`` is accepted but not consumed by scoring directly; it keeps
    the signature aligned with :mod:`backend.optimizer.constraints` so
    callers can pass the same kwargs to both modules. ``profit_range``
    is the (min, max) net_profit across the comparison set; pass
    ``None`` for a single-load context (the percentile then falls back
    to 50.0).
    """
    weights = _normalize_weights(carrier_settings)
    deadhead = _deadhead(driver, load, drive_times)
    deadhead_miles = float(deadhead["miles"]) if deadhead else 0.0
    deadhead_hours = float(deadhead["hours"]) if deadhead else 0.0
    costs = _cost_components(load, deadhead_miles, carrier_settings)
    revenue = float(load["rate"])
    net_profit = revenue - costs["deadhead"] - costs["loaded"] - costs["dwell"]

    sub_scores = _build_sub_scores(
        driver=driver,
        load=load,
        market_for_dest=market_for_dest,
        carrier_settings=carrier_settings,
        deadhead_miles=deadhead_miles,
        schedule=schedule or (),
        current_time=current_time or datetime.now(),
    )
    weighted_score = _weighted_score(sub_scores, weights)
    pp_range = profit_range if profit_range is not None else (net_profit, net_profit)
    pp = profit_percentile(net_profit, pp_range)
    final_score = _compose_final(weighted_score, net_profit, pp)

    return {
        "revenue": revenue,
        "deadhead_cost": costs["deadhead"],
        "loaded_cost": costs["loaded"],
        "dwell_cost": costs["dwell"],
        "fuel_cost": costs["fuel"],
        "net_profit": net_profit,
        "deadhead_miles": deadhead_miles,
        "deadhead_hours": deadhead_hours,
        "sub_scores": sub_scores,
        "weights": weights,
        "weighted_score": weighted_score,
        "profit_percentile": pp,
        "final_score": final_score,
    }


def score_multiple_loads(
    driver: Mapping[str, Any],
    truck: Mapping[str, Any],
    loads: Iterable[Mapping[str, Any]],
    carrier_settings: Mapping[str, Any],
    market_lookup: Mapping[str, Mapping[str, Any]],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    *,
    schedule: Iterable[Mapping[str, Any]] | None = None,
    current_time: datetime | None = None,
) -> list[tuple[Mapping[str, Any], dict[str, Any]]]:
    """Score every load in ``loads`` against ``driver``, sorted by final_score desc.

    The shared ``profit_range`` is computed once across the full input
    list so percentiles are comparable. ``market_lookup`` is keyed by
    destination city name; missing entries default to capacity_score 0.
    """
    loads_list = list(loads)
    sched = list(schedule) if schedule is not None else []
    profits = [
        _quick_net_profit(driver, load, carrier_settings, drive_times)
        for load in loads_list
    ]
    profit_range = (
        (min(profits), max(profits)) if profits else (0.0, 0.0)
    )
    scored: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    for load in loads_list:
        market = market_lookup.get(str(load["dest_city"]))
        breakdown = score_load(
            driver, truck, load, carrier_settings, market, drive_times,
            profit_range=profit_range,
            schedule=sched, current_time=current_time,
        )
        scored.append((load, breakdown))
    scored.sort(key=lambda pair: pair[1]["final_score"], reverse=True)
    return scored


def _quick_net_profit(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    carrier_settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> float:
    """Compute net_profit cheaply for shared profit_range pre-pass."""
    deadhead = _deadhead(driver, load, drive_times)
    miles = float(deadhead["miles"]) if deadhead else 0.0
    costs = _cost_components(load, miles, carrier_settings)
    return float(load["rate"]) - costs["deadhead"] - costs["loaded"] - costs["dwell"]


def _normalize_weights(carrier_settings: Mapping[str, Any]) -> dict[str, float]:
    """Return the 5 scoring weights summing to 1.0.

    The four named weights come from carrier_settings; the fifth
    (``rest_buffer``) is the residual ``1 - sum(named)``. If the named
    weights already exceed 1.0, all five are scaled so their total is 1
    (the residual is then 0).
    """
    named = {
        "market_capacity": float(carrier_settings["market_capacity_weight"]),
        "time_of_day": float(carrier_settings["time_of_day_weight"]),
        "deadhead_penalty": float(carrier_settings["deadhead_penalty_weight"]),
        "mile_fairness": float(carrier_settings["mile_fairness_weight"]),
    }
    named_sum = sum(named.values())
    if named_sum > 1.0:
        return {**{k: v / named_sum for k, v in named.items()}, "rest_buffer": 0.0}
    return {**named, "rest_buffer": max(0.0, 1.0 - named_sum)}


def _build_sub_scores(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    market_for_dest: Mapping[str, Any] | None,
    carrier_settings: Mapping[str, Any],
    deadhead_miles: float,
    schedule: Iterable[Mapping[str, Any]],
    current_time: datetime,
) -> dict[str, float]:
    """Compute every 0-100 sub-score for the driver-load pair."""
    capacity = int(market_for_dest["capacity_score"]) if market_for_dest else 0
    peak_end = str(market_for_dest["peak_hours_end"]) if market_for_dest else "23:59"
    rest_setting = float(carrier_settings["rest_buffer_hours"])
    target = int(carrier_settings["target_weekly_miles"])
    delivery = _coerce_dt(load["delivery_time"])
    pickup = _coerce_dt(load["pickup_time"])
    available = driver_available_at(
        driver, schedule, current_time, rest_buffer_hours=0.0, before=pickup,
    )
    buffer_hours = max(0.0, (pickup - available).total_seconds() / 3600.0)
    return {
        "market_positioning": _market_positioning_score(capacity),
        "time_of_day": _time_of_day_score(delivery, peak_end),
        "deadhead_penalty": _deadhead_penalty_score(deadhead_miles),
        "mile_fairness": _mile_fairness_score(
            float(driver["weekly_miles_completed"]), target,
            float(load["distance_miles"]),
        ),
        "rest_buffer": _rest_buffer_score(buffer_hours, rest_setting),
    }


def _weighted_score(
    sub_scores: Mapping[str, float], weights: Mapping[str, float]
) -> float:
    """Sum sub-scores weighted by the matching policy weight."""
    return (
        sub_scores["market_positioning"] * weights["market_capacity"]
        + sub_scores["time_of_day"] * weights["time_of_day"]
        + sub_scores["deadhead_penalty"] * weights["deadhead_penalty"]
        + sub_scores["mile_fairness"] * weights["mile_fairness"]
        + sub_scores["rest_buffer"] * weights["rest_buffer"]
    )


def _compose_final(
    weighted_score: float, net_profit: float, profit_pct: float
) -> float:
    """Blend weighted_score and profit percentile per spec.

    Negative net_profit caps the final score at 20 regardless of the
    weighted blend (unprofitable loads should never look attractive).
    """
    if net_profit < 0:
        return min(20.0, weighted_score)
    return weighted_score * 0.6 + profit_pct * 0.4


def _market_positioning_score(capacity_score: int) -> float:
    """``capacity_score * 10`` clamped to [0, 100]."""
    return max(0.0, min(100.0, capacity_score * 10.0))


def _time_of_day_score(delivery: datetime, peak_hours_end: str) -> float:
    """100 by peak end, drops linearly to 30 at +3h, 10 thereafter."""
    hh, mm = (int(p) for p in peak_hours_end.split(":")[:2])
    peak_end = delivery.replace(hour=hh, minute=mm, second=0, microsecond=0)
    delta = (delivery - peak_end).total_seconds() / 3600.0
    if delta <= 1.0:
        return 100.0
    if delta > 3.0:
        return 10.0
    return _interp(delta, [(1.0, 100.0), (3.0, 30.0)])


def _deadhead_penalty_score(deadhead_miles: float) -> float:
    """Linear-interp through (0,100), (50,80), (100,60), (200,30), (300,10)."""
    if deadhead_miles >= 300:
        return 10.0
    return _interp(
        deadhead_miles,
        [(0.0, 100.0), (50.0, 80.0), (100.0, 60.0), (200.0, 30.0), (300.0, 10.0)],
    )


def _mile_fairness_score(
    weekly_miles_completed: float,
    target_weekly_miles: int,
    load_distance_miles: float,
) -> float:
    """Reward loads that help the driver hit their weekly miles target."""
    if target_weekly_miles <= 0:
        return 60.0
    pct = weekly_miles_completed / target_weekly_miles
    if pct < 0.60:
        return 100.0 if load_distance_miles >= 300 else 60.0
    if pct < 0.80:
        return 80.0
    if pct <= 1.0:
        return 70.0
    return 60.0 if load_distance_miles <= 200 else 40.0


def _rest_buffer_score(buffer_hours: float, rest_buffer_setting: float) -> float:
    """Steep reward for hitting / exceeding the carrier's rest buffer setting."""
    if buffer_hours > rest_buffer_setting:
        return 100.0
    return _interp(
        buffer_hours,
        [(0.0, 0.0), (0.5, 10.0), (1.0, 30.0), (max(rest_buffer_setting, 1.0), 70.0)],
    )


def _cost_components(
    load: Mapping[str, Any],
    deadhead_miles: float,
    carrier_settings: Mapping[str, Any],
) -> dict[str, float]:
    """Return deadhead/loaded/dwell/fuel costs.

    Fuel is reported for transparency but is NOT subtracted from
    ``net_profit``; ``cost_per_mile`` already covers operating cost
    and double-counting would distort the profit signal.
    """
    cpm = float(carrier_settings["cost_per_mile"])
    dh_mult = float(carrier_settings["deadhead_cost_multiplier"])
    dwell_cph = float(carrier_settings["dwell_cost_per_hour"])
    fuel_pg = float(carrier_settings["fuel_cost_per_gallon"])
    avg_mpg = float(carrier_settings["avg_mpg"])
    distance = float(load["distance_miles"])
    dwell_hours = float(load["estimated_dwell_hours"])
    fuel_cost = (
        (deadhead_miles + distance) / avg_mpg * fuel_pg if avg_mpg > 0 else 0.0
    )
    return {
        "deadhead": deadhead_miles * cpm * dh_mult,
        "loaded": distance * cpm,
        "dwell": dwell_hours * dwell_cph,
        "fuel": fuel_cost,
    }


def _interp(x: float, pts: list[tuple[float, float]]) -> float:
    """Piecewise-linear interpolation across sorted (x, y) waypoints."""
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            if x1 == x0:
                return y0
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def _coerce_dt(value: Any) -> datetime:
    """Accept ISO-8601 strings or datetime objects from sqlite rows."""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _deadhead(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Look up deadhead between driver's current city and the load's origin."""
    origin = (str(driver["current_city"]), str(driver["current_state"]))
    dest = (str(load["origin_city"]), str(load["origin_state"]))
    if origin == dest:
        return {"hours": 0.0, "miles": 0}
    return drive_times.get((origin[0], origin[1], dest[0], dest[1]))


def _latest_relevant_delivery(
    driver: Mapping[str, Any],
    schedule_with_loads: Iterable[Mapping[str, Any]],
    before: datetime | None,
) -> datetime | None:
    """Return latest planned/active delivery for ``driver`` (optionally before T)."""
    driver_id = int(driver["id"])
    latest: datetime | None = None
    for row in schedule_with_loads:
        if int(row.get("driver_id", -1)) != driver_id:
            continue
        if str(row.get("status", "")) not in ("planned", "active"):
            continue
        delivery = row.get("delivery_time")
        if delivery is None:
            continue
        dt = _coerce_dt(delivery)
        if before is not None and dt >= before:
            continue
        if latest is None or dt > latest:
            latest = dt
    return latest
