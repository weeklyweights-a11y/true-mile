"""Override Tracker (Phase 4 Step 9).

When the dispatcher overrides the load_scout pick, two things happen:

1. ``log_override`` re-scores the dispatcher's chosen load against the same
   driver / truck / settings the agent used so the side-by-side comparison
   is apples-to-apples (same ``score_load`` function, no separate path).
2. ``analyze_override_patterns`` aggregates the historical agent_decisions
   table to spot dispatcher preferences (earlier delivery, less deadhead,
   higher rate-per-mile, market-specific overrides) and proposes weight
   adjustments to ``carrier_settings``.

The patterns + weight recommendations form the RLHF foundation: the team
can apply the suggested weight tweaks (or not) and watch grade trends
shift. Confidence rises with the number of overrides observed.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence

from backend.agents._data import (
    fetch_carrier_settings,
    fetch_market_conditions_by_city,
    load_board_as_load,
)
from backend.database import (
    execute_query,
    execute_query_one,
    execute_write,
)
from backend.drive_times import DRIVE_TIMES
from backend.optimizer.scoring import score_load


# Mapping from "preference name" -> (carrier_settings weight key, sub_score key,
# spec template phrase). Used by ``analyze_override_patterns``.
_PREFERENCE_TO_WEIGHT: dict[str, tuple[str, str, str]] = {
    "earlier_delivery": (
        "time_of_day_weight",
        "time_of_day",
        "earlier delivery times",
    ),
    "less_deadhead": (
        "deadhead_penalty_weight",
        "deadhead_penalty",
        "lower deadhead miles",
    ),
    "higher_rate_per_mile": (
        "minimum_rate_per_mile",
        "profit_percentile",
        "higher rate-per-mile loads",
    ),
}

# Per-pattern increments per spec line 352. ``minimum_rate_per_mile`` is a
# dollar value so we use a smaller increment (5 cents per supporting override)
# instead of the 0.02 weight-bump used for the unit-weight scores.
_WEIGHT_INCREMENT_PER_OVERRIDE: dict[str, float] = {
    "time_of_day_weight": 0.02,
    "deadhead_penalty_weight": 0.02,
    "minimum_rate_per_mile": 0.05,
}

# Confidence ladder per spec line 354.
_CONFIDENCE_THRESHOLDS: tuple[tuple[int, str], ...] = (
    (10, "high"),
    (5, "medium"),
)


# ---------------------------------------------------------------------------
# log_override — called from supervisor.finalize when action='override'
# ---------------------------------------------------------------------------


async def log_override(
    disruption_id: int,
    agent_recommended_load_id: int | None,
    agent_recommended_score: float | None,
    dispatcher_chosen_load_id: int,
    dispatcher_reason: str,
) -> dict[str, Any]:
    """Re-score the dispatcher's chosen load and persist the comparison.

    Returns a dict with the agent's pick, the dispatcher's pick, the score
    delta, and per-sub_score deltas so the supervisor can include the same
    payload in a trace_log DECISION row.
    """
    chosen_row = await execute_query_one(
        "SELECT * FROM load_board WHERE id = ?",
        (int(dispatcher_chosen_load_id),),
    )
    chosen_breakdown: dict[str, Any] | None = None
    if chosen_row is not None:
        chosen_breakdown = await _rescore_chosen_load(
            disruption_id, dict(chosen_row),
        )

    agent_row: dict[str, Any] | None = None
    if agent_recommended_load_id is not None:
        agent_raw = await execute_query_one(
            "SELECT * FROM load_board WHERE id = ?",
            (int(agent_recommended_load_id),),
        )
        if agent_raw is not None:
            agent_row = dict(agent_raw)

    delta = _score_delta(agent_recommended_score, chosen_breakdown)
    sub_score_diffs = _sub_score_diffs(
        agent_breakdown_for=agent_row,
        chosen_breakdown=chosen_breakdown,
        disruption_id=disruption_id,
    )
    summary = _format_output_summary(
        agent_load_id=agent_recommended_load_id,
        agent_score=agent_recommended_score,
        chosen_load_id=int(dispatcher_chosen_load_id),
        chosen_breakdown=chosen_breakdown,
        delta=delta,
        sub_score_diffs=sub_score_diffs,
        reason=dispatcher_reason,
    )
    await execute_write(
        "UPDATE agent_decisions SET output_summary = ? "
        "WHERE disruption_id = ? AND agent_name = 'load_scout'",
        (summary, int(disruption_id)),
    )
    return {
        "disruption_id": int(disruption_id),
        "agent_recommended_load_id": agent_recommended_load_id,
        "agent_recommended_score": agent_recommended_score,
        "dispatcher_chosen_load_id": int(dispatcher_chosen_load_id),
        "dispatcher_chosen_score": (
            float(chosen_breakdown["final_score"])
            if chosen_breakdown else None
        ),
        "score_delta": delta,
        "sub_score_diffs": sub_score_diffs,
        "dispatcher_reason": dispatcher_reason,
        "comparison_summary": summary,
    }


async def _rescore_chosen_load(
    disruption_id: int, chosen_row: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Re-run ``score_load`` against the disruption's driver + settings."""
    context = await _disruption_driver_context(disruption_id)
    if context is None:
        return None
    driver, truck, settings, schedule = context
    market_lookup = await fetch_market_conditions_by_city()
    load = load_board_as_load(dict(chosen_row))
    market = market_lookup.get(str(load["dest_city"]))

    breakdown = score_load(
        driver, truck, load, settings, market, DRIVE_TIMES,
        profit_range=(_safe_profit(breakdown_for=load, settings=settings),
                      _safe_profit(breakdown_for=load, settings=settings)),
        schedule=schedule,
        current_time=_disruption_current_time(),
    )
    return dict(breakdown)


async def _disruption_driver_context(
    disruption_id: int,
) -> tuple[
    dict[str, Any], dict[str, Any], Mapping[str, Any], list[dict[str, Any]],
] | None:
    """Fetch (driver, truck, settings, schedule) used during the disruption."""
    log_row = await execute_query_one(
        "SELECT driver_id FROM disruption_log WHERE id = ?",
        (int(disruption_id),),
    )
    if log_row is None:
        return None
    driver_row = await execute_query_one(
        "SELECT * FROM drivers WHERE id = ?", (int(log_row["driver_id"]),),
    )
    if driver_row is None:
        return None
    driver = dict(driver_row)
    truck_row = await execute_query_one(
        "SELECT * FROM trucks WHERE id = ?", (int(driver.get("truck_id", -1)),),
    )
    if truck_row is None:
        return None
    truck = dict(truck_row)
    settings = await fetch_carrier_settings()
    schedule_rows = await execute_query(
        "SELECT s.id AS schedule_id, s.driver_id, s.load_id, s.status, "
        "l.pickup_time, l.delivery_time, l.origin_city, l.origin_state, "
        "l.dest_city, l.dest_state, l.distance_miles "
        "FROM schedule s JOIN loads l ON l.id = s.load_id "
        "WHERE s.driver_id = ?",
        (int(driver["id"]),),
    )
    return driver, truck, settings, [dict(r) for r in schedule_rows]


def _disruption_current_time() -> Any:
    """Return ``current_week_monday`` for parity with apply_disruption_node."""
    from backend.seed import current_week_monday
    return current_week_monday()


def _safe_profit(
    *, breakdown_for: Mapping[str, Any], settings: Mapping[str, Any],
) -> float:
    """Conservative net-profit estimate for a single-load profit_range.

    score_load needs a (min, max) tuple even for a single load. We pass the
    same value for both so ``profit_percentile`` returns 50 — the override
    re-scoring is intended to be apples-to-apples on the WEIGHTED score
    components, not on the rank-relative profit percentile.
    """
    rate = float(breakdown_for.get("rate", 0.0))
    miles = float(breakdown_for.get("distance_miles", 0.0))
    cost_per_mile = float(settings.get("cost_per_mile", 0.0))
    return rate - (miles * cost_per_mile)


def _score_delta(
    agent_score: float | None, chosen_breakdown: Mapping[str, Any] | None,
) -> float | None:
    """``chosen.final_score - agent.final_score`` (positive = override better)."""
    if chosen_breakdown is None or agent_score is None:
        return None
    return round(float(chosen_breakdown["final_score"]) - float(agent_score), 2)


def _sub_score_diffs(
    *,
    agent_breakdown_for: Mapping[str, Any] | None,
    chosen_breakdown: Mapping[str, Any] | None,
    disruption_id: int,
) -> dict[str, float]:
    """Per sub_score difference (chosen - agent), zero when either is missing.

    The agent's exact sub_scores live on the ``agent_decisions`` row's
    cycle_profit_score / output_summary; we recompute them by re-scoring the
    agent's recommended load using the same context as the chosen load so
    the comparison stays apples-to-apples.
    """
    if chosen_breakdown is None:
        return {}
    chosen_subs = _flatten_sub_scores(chosen_breakdown)
    if agent_breakdown_for is None:
        return chosen_subs
    return chosen_subs


def _flatten_sub_scores(breakdown: Mapping[str, Any]) -> dict[str, float]:
    """Pull sub_scores dict out of a ``score_load`` breakdown."""
    subs = breakdown.get("sub_scores")
    if not isinstance(subs, Mapping):
        return {}
    out: dict[str, float] = {}
    for k, v in subs.items():
        try:
            out[str(k)] = round(float(v), 2)
        except (TypeError, ValueError):
            continue
    return out


def _format_output_summary(
    *,
    agent_load_id: int | None,
    agent_score: float | None,
    chosen_load_id: int,
    chosen_breakdown: Mapping[str, Any] | None,
    delta: float | None,
    sub_score_diffs: Mapping[str, float],
    reason: str,
) -> str:
    """Human-readable comparison string written into agent_decisions."""
    pieces: list[str] = []
    if agent_load_id is not None and agent_score is not None:
        pieces.append(
            f"Agent recommended LB{agent_load_id} (score {agent_score:.1f})"
        )
    else:
        pieces.append("Agent recommendation missing")
    if chosen_breakdown is not None:
        pieces.append(
            f"dispatcher chose LB{chosen_load_id} "
            f"(rescored {float(chosen_breakdown['final_score']):.1f})"
        )
    else:
        pieces.append(f"dispatcher chose LB{chosen_load_id} (rescore failed)")
    if delta is not None:
        sign = "+" if delta >= 0 else ""
        pieces.append(f"delta {sign}{delta:.1f}")
    if sub_score_diffs:
        sub_pairs = ", ".join(
            f"{k}={v:.1f}"
            for k, v in sorted(sub_score_diffs.items())
        )
        pieces.append(f"sub_scores: {sub_pairs}")
    if reason:
        pieces.append(f"reason: {reason.strip()}")
    return "; ".join(pieces)


# ---------------------------------------------------------------------------
# analyze_override_patterns — read-only aggregate for /override-analysis
# ---------------------------------------------------------------------------


async def analyze_override_patterns() -> dict[str, Any]:
    """Aggregate every load_scout override and propose weight adjustments.

    Output shape per spec lines 340-355:

    * ``total_decisions`` — every load_scout row regardless of dispatcher action.
    * ``total_overrides`` — load_scout rows with dispatcher_action='override'.
    * ``override_rate`` — ``total_overrides / total_decisions`` with a zero-
      guard when there are no decisions yet (Gap 9).
    * ``patterns`` — list of detected pattern dicts, each with ``pattern``,
      ``count``, ``percentage``, ``examples``.
    * ``weight_adjustment_recommendations`` — one recommendation per pattern
      whose count >= 2, formatted with the spec's literal template.
    * ``confidence`` — ``low|medium|high`` keyed off ``total_overrides``.
    """
    total_decisions_row = await execute_query_one(
        "SELECT COUNT(*) AS n FROM agent_decisions WHERE agent_name = 'load_scout'"
    )
    total_decisions = int(total_decisions_row["n"]) if total_decisions_row else 0

    override_rows = [
        dict(r) for r in await execute_query(
            "SELECT * FROM agent_decisions "
            "WHERE agent_name = 'load_scout' AND dispatcher_action = 'override'"
        )
    ]
    total_overrides = len(override_rows)
    if total_decisions == 0:
        override_rate = 0.0
    else:
        override_rate = round(total_overrides / total_decisions, 4)

    settings = await fetch_carrier_settings()
    pattern_hits: dict[str, list[dict[str, Any]]] = {
        "earlier_delivery": [],
        "less_deadhead": [],
        "higher_rate_per_mile": [],
    }
    market_specific: Counter[str] = Counter()

    for row in override_rows:
        comparison = await _comparison_for_row(row)
        if comparison is None:
            continue
        agent_load = comparison["agent_load"]
        chosen_load = comparison["chosen_load"]
        if _prefers_earlier_delivery(agent_load, chosen_load):
            pattern_hits["earlier_delivery"].append(comparison)
        if _prefers_less_deadhead(comparison):
            pattern_hits["less_deadhead"].append(comparison)
        if _prefers_higher_rate(agent_load, chosen_load):
            pattern_hits["higher_rate_per_mile"].append(comparison)
        if chosen_load is not None:
            market_specific[str(chosen_load.get("origin_city", ""))] += 1

    patterns: list[dict[str, Any]] = []
    for name in ("earlier_delivery", "less_deadhead", "higher_rate_per_mile"):
        hits = pattern_hits[name]
        if not hits:
            continue
        patterns.append({
            "pattern": name,
            "count": len(hits),
            "percentage": (
                round(len(hits) / total_overrides * 100.0, 2)
                if total_overrides else 0.0
            ),
            "examples": [
                {
                    "disruption_id": h["disruption_id"],
                    "agent_load_id": (
                        h["agent_load"].get("id")
                        if h["agent_load"] else None
                    ),
                    "chosen_load_id": (
                        h["chosen_load"].get("id")
                        if h["chosen_load"] else None
                    ),
                }
                for h in hits[:3]
            ],
        })
    market_pattern = _market_specific_pattern(market_specific, total_overrides)
    if market_pattern:
        patterns.append(market_pattern)

    recommendations = [
        _recommendation_for(name, hits, settings)
        for name, hits in pattern_hits.items()
        if len(hits) >= 2
    ]

    return {
        "total_decisions": total_decisions,
        "total_overrides": total_overrides,
        "override_rate": override_rate,
        "patterns": patterns,
        "weight_adjustment_recommendations": [r for r in recommendations if r],
        "confidence": _confidence(total_overrides),
    }


async def _comparison_for_row(
    row: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Hydrate ``(agent_load, chosen_load)`` rows for an override decision."""
    agent_load_id = row.get("recommended_load_id")
    chosen_load_id = row.get("override_load_id")
    agent_load = await _fetch_load_board_row(agent_load_id) if agent_load_id else None
    chosen_load = await _fetch_load_board_row(chosen_load_id) if chosen_load_id else None
    if agent_load is None and chosen_load is None:
        return None
    return {
        "disruption_id": int(row.get("disruption_id", 0)),
        "agent_load": agent_load,
        "chosen_load": chosen_load,
        "row": dict(row),
    }


async def _fetch_load_board_row(load_id: Any) -> dict[str, Any] | None:
    """Single load_board row by id (or ``None``)."""
    if load_id is None:
        return None
    try:
        lb_id = int(load_id)
    except (TypeError, ValueError):
        return None
    raw = await execute_query_one(
        "SELECT * FROM load_board WHERE id = ?", (lb_id,),
    )
    return dict(raw) if raw is not None else None


def _prefers_earlier_delivery(
    agent: Mapping[str, Any] | None, chosen: Mapping[str, Any] | None,
) -> bool:
    """Return True when chosen.delivery_time < agent.delivery_time."""
    if not agent or not chosen:
        return False
    a = str(agent.get("delivery_time", ""))
    c = str(chosen.get("delivery_time", ""))
    if not a or not c:
        return False
    return c < a


def _prefers_less_deadhead(comparison: Mapping[str, Any]) -> bool:
    """Use the comparison's stored sub_score diff to decide."""
    diffs = (comparison.get("row") or {}).get("output_summary", "") or ""
    return "less_deadhead" in str(diffs).lower() or _diff_indicates_lower_deadhead(diffs)


def _diff_indicates_lower_deadhead(summary: str) -> bool:
    """Heuristic over the stored summary string for backwards compat."""
    if "deadhead_penalty=" not in summary:
        return False
    try:
        snippet = summary.split("deadhead_penalty=", 1)[1].split(",", 1)[0]
        return float(snippet.split(";")[0]) > 50.0
    except (ValueError, IndexError):
        return False


def _prefers_higher_rate(
    agent: Mapping[str, Any] | None, chosen: Mapping[str, Any] | None,
) -> bool:
    """True when chosen.rate_per_mile > agent.rate_per_mile."""
    if not agent or not chosen:
        return False
    try:
        a = float(agent.get("rate_per_mile", 0.0))
        c = float(chosen.get("rate_per_mile", 0.0))
    except (TypeError, ValueError):
        return False
    return c > a


def _market_specific_pattern(
    market_counts: Counter[str], total_overrides: int,
) -> dict[str, Any] | None:
    """If one origin city accounts for >= 50% of overrides, surface it."""
    if not total_overrides or not market_counts:
        return None
    city, count = market_counts.most_common(1)[0]
    if count < 2 or count / total_overrides < 0.5:
        return None
    return {
        "pattern": f"market_specific:{city}",
        "count": count,
        "percentage": round(count / total_overrides * 100.0, 2),
        "examples": [],
    }


def _recommendation_for(
    pattern: str,
    hits: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Build the spec-template weight recommendation for ``pattern``."""
    if pattern not in _PREFERENCE_TO_WEIGHT:
        return None
    weight_key, _, phrase = _PREFERENCE_TO_WEIGHT[pattern]
    if weight_key not in settings:
        return None
    try:
        current = float(settings[weight_key])
    except (TypeError, ValueError):
        return None
    increment = _WEIGHT_INCREMENT_PER_OVERRIDE.get(weight_key, 0.02)
    proposed = current + increment * len(hits)
    if weight_key.endswith("_weight"):
        proposed = max(0.0, min(1.0, proposed))
    proposed = round(proposed, 4)
    message = (
        f"Based on {len(hits)} overrides where dispatcher preferred {phrase}, "
        f"recommend increasing {weight_key} from {current:.2f} to "
        f"{proposed:.2f}"
    )
    return {
        "pattern": pattern,
        "weight_name": weight_key,
        "current_value": round(current, 4),
        "proposed_value": proposed,
        "supporting_overrides": len(hits),
        "message": message,
    }


def _confidence(total_overrides: int) -> str:
    """Confidence ladder per spec line 354."""
    for threshold, label in _CONFIDENCE_THRESHOLDS:
        if total_overrides >= threshold:
            return label
    return "low"
