"""Load Scout agent — scores feasible load_board entries and recommends one.

This is the hero agent for the demo (PHASE_3_SPEC line 122). For each open gap
it filters the load_board through every hard constraint, scores the survivors
via :func:`backend.optimizer.scoring.score_load`, then asks Gemini for a
plain-English reasoning paragraph explaining why the top pick beat the rest.

Per the audit-pass-2 ``Multi-gap selection`` decision the agent processes only
the most-urgent gap (``open_gaps`` sorted by ``available_from``); other gaps
remain in state for the dispatcher to see and Schedule Monitor to surface.

Trace events (Gap I): ``started`` (with loads_on_board count), one ``blocked``
event per filtered-out load (failing constraint name + explanation), one
``decision`` event when the top pick is chosen (selected_load_id, final_score,
runner_up_id, delta_score, 1-line reasoning), ``completed`` (counts).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.agents._data import (
    driver_schedule_with_loads,
    fetch_available_load_board,
    fetch_carrier_settings,
    fetch_driver,
    fetch_market_conditions_by_city,
    fetch_truck,
    load_board_as_load,
)
from backend.agents.llm_client import call_gemini, fallback_warn
from backend.agents.state import DispatchState
from backend.drive_times import DRIVE_TIMES
from backend.guardrails import GuardrailResult
from backend.guardrails.feasibility import check_appointment_feasibility
from backend.guardrails.rate_check import check_rate_sanity
from backend.guardrails.validator import (
    log_blocked_load,
    validate_hard_constraints,
)
from backend.models import TraceComponent, TraceEventType
from backend.optimizer.constraints import ConstraintResult
from backend.optimizer.scoring import score_load
from backend.optimizer import engine as engine_module
from backend.tracer.trace_logger import log_trace


_SYSTEM_PROMPT: str = (
    "You are a senior trucking dispatcher reasoning about load selection by "
    "cycle profit (revenue minus deadhead, dwell, and loaded miles, plus "
    "weighted bonuses for market positioning, mile fairness, and time-of-day).\n\n"
    "Trucking domain rules to apply:\n"
    "- In a low-capacity destination market (capacity_score < 5), prefer the "
    "load with earlier delivery so the driver finishes before the market dries "
    "up and can find a next load same day.\n"
    "- In a high-capacity destination market (capacity_score >= 5), prefer "
    "the higher-rate load even if it delivers later, because there will still "
    "be loads available afterward.\n"
    "- Same-terminal positioning matters: a cheaper load that places the "
    "driver near their next dedicated lane is worth more than an expensive "
    "load that strands them.\n"
    "- Always cite specific numbers (rate, rate_per_mile, deadhead_miles, "
    "final_score deltas) — never speak in generalities.\n\n"
    "Output requirements:\n"
    "- 3-5 sentences, conversational tone.\n"
    "- Name the selected load by ID and route, cite its rate.\n"
    "- Explain why it beat the runner-up using SPECIFIC sub-score deltas.\n"
    "- Reference market capacity AND time-of-day if either drove the choice.\n"
    "- Mention any meaningful trade-off (e.g. less revenue but better "
    "positioning)."
)


def _format_top_loads(scored: list[dict[str, Any]]) -> str:
    """Render the top 3-5 scored loads as a numbered list for the prompt."""
    lines: list[str] = []
    for idx, entry in enumerate(scored[:5], start=1):
        load = entry["load"]
        scoring = entry["scoring"]
        sub = scoring.get("sub_scores", {})
        lines.append(
            f"{idx}. LB{load['id']} {load['origin_city']} -> "
            f"{load['dest_city']}, ${load['rate']:.0f} "
            f"(${load['rate_per_mile']:.2f}/mi), "
            f"deadhead {scoring['deadhead_miles']:.0f}mi, "
            f"final_score={scoring['final_score']:.1f}, "
            f"net_profit=${scoring['net_profit']:.0f}, "
            f"market={sub.get('market_positioning', 0):.0f}, "
            f"time_of_day={sub.get('time_of_day', 0):.0f}, "
            f"deadhead_penalty={sub.get('deadhead_penalty', 0):.0f}"
        )
    return "\n".join(lines)


def _build_prompt(
    gap: dict[str, Any], brief: dict[str, Any], scored: list[dict[str, Any]]
) -> str:
    """Compose the Gemini prompt: gap context + market brief + top-N loads."""
    current = brief.get("current_market", {}) if brief else {}
    parts: list[str] = []
    parts.append(
        f"Open gap: driver {gap.get('driver_name', '?')} (id "
        f"{gap.get('driver_id')}) is empty in {gap.get('location_city')}, "
        f"{gap.get('location_state')} from {gap.get('available_from')} "
        f"for ~{gap.get('gap_hours', '?')}h. Equipment: "
        f"{gap.get('equipment_type', '?')}."
    )
    if current:
        parts.append(
            f"Current market: capacity {current.get('capacity_score', 0)}/10, "
            f"avg outbound rate ${current.get('avg_outbound_rate_per_mile', 0):.2f}/mi, "
            f"~{current.get('avg_loads_available_daily', 0)} loads/day. "
            f"Off-peak={current.get('is_off_peak', False)}. "
            f"Recommendation: {brief.get('recommendation', 'unknown')}."
        )
    parts.append("Top scored candidates:")
    parts.append(_format_top_loads(scored))
    parts.append(
        "Explain in 3-5 sentences why the #1 candidate beats the runner-up. "
        "Cite specific numbers."
    )
    return "\n\n".join(parts)


def _stub_reasoning(scored: list[dict[str, Any]], brief: dict[str, Any]) -> str:
    """Templated reasoning when Gemini is unavailable. Carries cited specifics."""
    if not scored:
        return "No feasible loads found for this gap."
    top = scored[0]
    top_load = top["load"]
    top_score = top["scoring"]
    top_sub = top_score.get("sub_scores", {})
    runner_id = "n/a"
    delta = 0.0
    runner_sub: dict[str, Any] = {}
    if len(scored) > 1:
        runner = scored[1]
        runner_id = f"LB{runner['load']['id']}"
        delta = top_score["final_score"] - runner["scoring"]["final_score"]
        runner_sub = runner["scoring"].get("sub_scores", {})
    rec = brief.get("recommendation", "unknown") if brief else "unknown"
    return (
        f"Selected LB{top_load['id']} ({top_load['origin_city']} -> "
        f"{top_load['dest_city']}, ${top_load['rate']:.0f}, "
        f"${top_load['rate_per_mile']:.2f}/mi) over {runner_id}. "
        f"Cycle profit edge: {delta:.1f} pts (final_score "
        f"{top_score['final_score']:.1f} vs runner-up). "
        f"Net profit: ${top_score['net_profit']:.0f} after "
        f"{top_score['deadhead_miles']:.0f}mi deadhead. "
        f"Market brief: {rec}. "
        f"Sub-score deltas: deadhead {top_sub.get('deadhead_penalty', 0):.0f} "
        f"vs {runner_sub.get('deadhead_penalty', 0):.0f}, "
        f"time-of-day {top_sub.get('time_of_day', 0):.0f} "
        f"vs {runner_sub.get('time_of_day', 0):.0f}, "
        f"market-positioning {top_sub.get('market_positioning', 0):.0f} "
        f"vs {runner_sub.get('market_positioning', 0):.0f}."
    )


def _select_first_gap(open_gaps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the most-urgent gap by available_from. None if no gaps."""
    if not open_gaps:
        return None
    return sorted(open_gaps, key=lambda g: str(g.get("available_from", "")))[0]


_HOS_NAMES: tuple[str, ...] = ("HOS Driving Limit", "HOS Rolling Window")
_EQUIPMENT_NAMES: tuple[str, ...] = ("Equipment Match",)
_TIME_WINDOW_NAMES: tuple[str, ...] = ("Pickup Time Window",)


def _classify_block(constraint_name: str) -> str:
    """Bucket a ConstraintResult.constraint_name into HOS/equipment/time/other."""
    if constraint_name in _HOS_NAMES:
        return "hos"
    if constraint_name in _EQUIPMENT_NAMES:
        return "equipment"
    if constraint_name in _TIME_WINDOW_NAMES:
        return "time_window"
    return "other"


async def _filter_and_score(
    gap: dict[str, Any],
    rejected_ids: set[int],
    disruption_id: int | None,
) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
    """Filter the load board for ``gap``'s driver, score survivors.

    Sequentially runs G1 (Hard Constraint Validator), G5 (Appointment
    Feasibility), and G3 (Rate Sanity) per load. G1/G5 BLOCK; G3 only
    flags. The seven ``ConstraintResult`` rows from G1 are copied into
    each scored entry's ``constraint_report`` so the existing Phase 3
    response shape (``FeasibleLoadResponse`` /``ScoredLoadResponse``)
    keeps parsing.

    Returns ``(scored_entries, total_scanned, block_breakdown)`` where
    ``block_breakdown`` carries per-bucket counts (``hos``, ``equipment``,
    ``time_window``, ``feasibility``, ``other``) so the supervisor's
    completion trace can render the exact spec template.
    """
    driver_id = int(gap["driver_id"])
    driver = await fetch_driver(driver_id)
    if not driver:
        return [], 0, _empty_block_breakdown()
    truck = await fetch_truck(int(driver["truck_id"]))
    if not truck:
        return [], 0, _empty_block_breakdown()
    settings = await fetch_carrier_settings()
    schedule = await driver_schedule_with_loads(driver_id)
    market_lookup = await fetch_market_conditions_by_city()
    raw_lb = await fetch_available_load_board()

    now = datetime.now()
    feasible: list[
        tuple[dict[str, Any], list[ConstraintResult],
              list[GuardrailResult]]
    ] = []
    block_breakdown = _empty_block_breakdown()

    for raw in raw_lb:
        if int(raw["id"]) in rejected_ids:
            continue
        load = load_board_as_load(raw)

        g1 = validate_hard_constraints(
            driver, truck, load, settings, DRIVE_TIMES, schedule, now,
        )
        if not g1.get("passed"):
            await log_blocked_load(g1, driver, load, disruption_id)
            raw_results: list[ConstraintResult] = list(g1.get("raw_results", []))
            failed = next((r for r in raw_results if not r.passed), None)
            if failed:
                block_breakdown[_classify_block(failed.constraint_name)] += 1
            else:
                block_breakdown["other"] += 1
            continue

        g5 = check_appointment_feasibility(
            driver, load, settings, DRIVE_TIMES, now, schedule,
        )
        if g5.get("passed") is False:
            block_breakdown["feasibility"] += 1
            if disruption_id is not None:
                await log_trace(
                    TraceComponent.GUARDRAIL,
                    TraceEventType.BLOCKED,
                    str(g5.get("message", "")),
                    disruption_id=disruption_id,
                    details=dict(g5.get("details") or {}, **{
                        "buffer_minutes": int(g5.get("buffer_minutes", 0)),
                        "pickup_deadline": g5.get("pickup_deadline"),
                        "earliest_arrival": g5.get("earliest_arrival"),
                    }),
                )
            continue

        market_origin = market_lookup.get(str(load["origin_city"]))
        g3 = check_rate_sanity(load, market_origin, settings)
        warnings: list[GuardrailResult] = []
        if not g3.get("passed"):
            warnings.append(g3)
            if disruption_id is not None:
                await log_trace(
                    TraceComponent.GUARDRAIL,
                    TraceEventType.WARNING,
                    str(g3.get("message", "")),
                    disruption_id=disruption_id,
                    details=dict(g3.get("details") or {}),
                )

        raw_results = list(g1.get("raw_results", []))
        feasible.append((load, raw_results, warnings))

    if not feasible:
        total_blocked = sum(block_breakdown.values())
        if disruption_id is not None:
            await log_trace(
                TraceComponent.LOAD_SCOUT, TraceEventType.COMPLETED,
                f"No feasible loads (scanned={len(raw_lb)}, "
                f"blocked={total_blocked})",
                disruption_id=disruption_id,
                details={
                    "scanned": len(raw_lb), "blocked": total_blocked,
                    "feasible": 0, "block_breakdown": block_breakdown,
                },
            )
        return [], len(raw_lb), block_breakdown

    profits = [
        engine_module.pair_net_profit(driver, l, settings, DRIVE_TIMES)
        for l, _, _ in feasible
    ]
    profit_range = (min(profits), max(profits)) if profits else (0.0, 0.0)
    scored: list[dict[str, Any]] = []
    for load, results, warnings in feasible:
        market = market_lookup.get(str(load["dest_city"]))
        breakdown = score_load(
            driver, truck, load, settings, market, DRIVE_TIMES,
            profit_range=profit_range, schedule=schedule, current_time=now,
        )
        if warnings:
            breakdown = dict(breakdown)
            breakdown["warnings"] = [dict(w) for w in warnings]
        scored.append({
            "load_board_id": int(load["id"]),
            "load": load,
            "scoring": breakdown,
            "constraint_report": [
                {"constraint_name": r.constraint_name,
                 "passed": r.passed, "explanation": r.explanation}
                for r in results
            ],
        })
    scored.sort(key=lambda s: s["scoring"]["final_score"], reverse=True)
    return scored, len(raw_lb), block_breakdown


def _empty_block_breakdown() -> dict[str, int]:
    """Initial counts dict for the spec-template summary trace."""
    return {
        "hos": 0,
        "equipment": 0,
        "time_window": 0,
        "feasibility": 0,
        "other": 0,
    }


async def load_scout_node(state: DispatchState) -> DispatchState:
    """LangGraph node: first-gap-only scoring + reasoning into state."""
    open_gaps = state.get("open_gaps") or []
    gap = _select_first_gap(open_gaps)
    disruption_id = state.get("disruption_id") or None
    if gap is None:
        state["scored_loads"] = []
        state["selected_load"] = None
        return state

    rejected_ids = set(state.get("rejected_load_ids") or [])
    if disruption_id is not None:
        await log_trace(
            TraceComponent.LOAD_SCOUT, TraceEventType.STARTED,
            f"Scoring loads for driver {gap.get('driver_id')} gap",
            disruption_id=disruption_id,
            details={
                "driver_id": gap.get("driver_id"),
                "gap_id": f"{gap.get('driver_id')}_{gap.get('available_from')}",
            },
        )

    scored, scanned, block_breakdown = await _filter_and_score(
        gap, rejected_ids, disruption_id,
    )
    state["scored_loads"] = scored

    if not scored:
        state["selected_load"] = None
        return state

    top = scored[0]
    runner = scored[1] if len(scored) > 1 else None
    delta = (
        top["scoring"]["final_score"] - runner["scoring"]["final_score"]
        if runner else 0.0
    )

    briefs = state.get("market_briefs") or {}
    brief = briefs.get(f"{gap.get('driver_id')}_{gap.get('available_from')}", {})
    prompt = _build_prompt(gap, brief, scored)
    response = await call_gemini(
        prompt, system=_SYSTEM_PROMPT,
        max_tokens=500, temperature=0.3, response_format="text",
    )
    if response and response.strip():
        reasoning = response.strip()
    else:
        fallback_warn("load_scout", "gemini returned no text")
        reasoning = _stub_reasoning(scored, brief)

    state["selected_load"] = {
        "load_board_id": top["load_board_id"],
        "load": top["load"],
        "scoring": top["scoring"],
        "constraint_report": top["constraint_report"],
        "reasoning": reasoning,
        "gap": gap,
    }

    if disruption_id is not None:
        await log_trace(
            TraceComponent.LOAD_SCOUT, TraceEventType.DECISION,
            f"Selected LB{top['load_board_id']} (final_score "
            f"{top['scoring']['final_score']:.1f})",
            disruption_id=disruption_id,
            details={
                "selected_load_id": top["load_board_id"],
                "final_score": top["scoring"]["final_score"],
                "runner_up_id": runner["load_board_id"] if runner else None,
                "delta_score": delta,
                "reasoning_summary": reasoning[:200],
            },
        )
        total_blocked = sum(block_breakdown.values())
        summary = (
            f"{scanned} loads scanned -> {total_blocked} blocked by "
            f"guardrails ({block_breakdown['hos']} HOS, "
            f"{block_breakdown['equipment']} equipment, "
            f"{block_breakdown['time_window']} time window, "
            f"{block_breakdown['feasibility']} feasibility) -> "
            f"{len(scored)} scored -> top pick passes all guardrails ✓"
        )
        await log_trace(
            TraceComponent.LOAD_SCOUT, TraceEventType.COMPLETED,
            summary,
            disruption_id=disruption_id,
            details={
                "scanned": scanned,
                "blocked": total_blocked,
                "block_breakdown": block_breakdown,
                "feasible_count": len(scored),
            },
        )
    return state
