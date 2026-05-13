"""G2 — Profitability Floor guardrail.

Inspects the top-scoring entry in ``scored_loads`` against the carrier's
``profitability_floor_score`` setting. If the best available load scores
below the floor, the guardrail flips to ``warning=True`` and builds a
repositioning recommendation: the nearest reachable city with
``capacity_score >= 7``, including drive hours, miles, estimated deadhead
cost, and a daily-loads count from ``market_conditions``.

G2 NEVER blocks the flow. ``selected_load`` still progresses to
``broker_outreach``; the recommendation rides alongside as
``selected_load['repositioning_recommendation']`` so the dispatcher gets
"best of bad options" + "consider repositioning" in the same panel.

The recommendation message follows the spec template verbatim:
``"No profitable loads available for this gap. Best option scores
{top}/100 (below carrier floor of {floor}). Recommend repositioning Driver
{name} to {dest_city}, {dest_state} ({hours}h, {miles}mi, estimated deadhead
cost ${cost:,.0f}). {dest_city} has capacity score {score}/10 with
{daily_loads} loads available daily. Expected to find a profitable load
within 4-6 hours of arrival."``
"""

from __future__ import annotations

from typing import Any, Mapping

from backend.drive_times import get_all_reachable_cities
from backend.guardrails import GuardrailResult


_MIN_REPOSITION_CAPACITY = 7


def check_profitability_floor(
    scored_loads: list[dict[str, Any]],
    settings: Mapping[str, Any],
    gap: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    market_lookup: Mapping[str, Mapping[str, Any]],
) -> GuardrailResult:
    """Inspect ``scored_loads[0]`` vs the carrier's profitability floor.

    ``scored_loads`` MUST be sorted ``final_score`` descending — load_scout
    already does this. ``market_lookup`` is the city-keyed dict returned by
    ``fetch_market_conditions_by_city``; it is consulted for capacity_score
    + daily_loads of the recommended repositioning destination.

    Returns a ``GuardrailResult`` whose ``severity`` is:
      - ``'none'`` if the top score is at or above the floor (passing),
      - ``'major'`` if below the floor and a repositioning destination exists,
      - ``'minor'`` if below the floor but no destination has capacity >= 7
        (still warns the dispatcher; just no actionable suggestion).
    """
    floor = float(settings.get("profitability_floor_score", 40))

    if not scored_loads:
        return GuardrailResult(
            name="profitability_floor",
            passed=True,
            severity="none",
            message=(
                f"No scored loads to check against floor {floor:.0f}/100."
            ),
            details={"floor": floor, "top_score": None},
            warning=False,
        )

    top = scored_loads[0]
    top_score = float(top.get("scoring", {}).get("final_score", 0.0))

    if top_score >= floor:
        return GuardrailResult(
            name="profitability_floor",
            passed=True,
            severity="none",
            message=(
                f"Top load scores {top_score:.0f}/100, above carrier floor "
                f"of {floor:.0f}/100."
            ),
            details={"floor": floor, "top_score": top_score},
            warning=False,
        )

    recommendation = _build_repositioning(
        gap, settings, drive_times, market_lookup,
    )
    if recommendation is None:
        return GuardrailResult(
            name="profitability_floor",
            passed=False,
            severity="minor",
            message=(
                f"Top load scores {top_score:.0f}/100, below carrier floor "
                f"of {floor:.0f}/100. No high-capacity reposition "
                f"destination is reachable within the gap window."
            ),
            details={"floor": floor, "top_score": top_score},
            warning=True,
        )

    driver_name = str(gap.get("driver_name", "?"))
    msg = (
        f"No profitable loads available for this gap. "
        f"Best option scores {top_score:.0f}/100 (below carrier floor of "
        f"{floor:.0f}). "
        f"Recommend repositioning Driver {driver_name} to "
        f"{recommendation['dest_city']}, {recommendation['dest_state']} "
        f"({recommendation['drive_hours']:.1f}h, "
        f"{recommendation['miles']:.0f}mi, estimated deadhead cost "
        f"${recommendation['deadhead_cost']:,.0f}). "
        f"{recommendation['dest_city']} has capacity score "
        f"{recommendation['market_score']}/10 with "
        f"{recommendation['daily_loads']} loads available daily. "
        f"Expected to find a profitable load within 4-6 hours of arrival."
    )

    return GuardrailResult(
        name="profitability_floor",
        passed=False,
        severity="major",
        message=msg,
        details={"floor": floor, "top_score": top_score},
        warning=True,
        repositioning_recommendation=recommendation,
    )


def _build_repositioning(
    gap: Mapping[str, Any],
    settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    market_lookup: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Pick the closest reachable city with capacity_score >= 7 and price it.

    Returns ``None`` if no reachable city has the required capacity or the
    gap location is missing — the caller treats both cases as a "minor"
    warning (no actionable suggestion).
    """
    gap_city = str(gap.get("gap_city") or gap.get("location_city") or "")
    gap_state = str(gap.get("gap_state") or gap.get("location_state") or "")
    gap_hours = float(gap.get("gap_hours", 0.0))
    if not gap_city or not gap_state or gap_hours <= 0:
        return None

    candidates = get_all_reachable_cities(gap_city, gap_state, gap_hours)
    cpm = float(settings.get("cost_per_mile", 1.65))
    dh_mult = float(settings.get("deadhead_cost_multiplier", 1.0))

    for entry in candidates:
        market = market_lookup.get(str(entry["city"]))
        if not market:
            continue
        capacity = int(market.get("capacity_score", 0))
        if capacity < _MIN_REPOSITION_CAPACITY:
            continue
        miles = float(entry["miles"])
        deadhead_cost = miles * cpm * dh_mult
        return {
            "dest_city": str(entry["city"]),
            "dest_state": str(entry["state"]),
            "drive_hours": float(entry["hours"]),
            "miles": miles,
            "deadhead_cost": deadhead_cost,
            "market_score": capacity,
            "daily_loads": int(market.get("avg_loads_available_daily", 0)),
        }
    return None
