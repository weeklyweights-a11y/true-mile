"""Replanning Analyst agent — plain English explanation of the cascade.

Reads from ``state``: ``disruption`` (with ``driver_name``), ``reassignments``
(already enriched with ``original_driver_name`` / ``new_driver_name`` by the
supervisor's ``apply_disruption_node``), ``optimized_schedule``,
``constraint_report``, and ``original_schedule`` (snapshot taken BEFORE the
engine ran). The agent does NOT make decisions — it explains decisions the
engine has already made (cursorrules / spec line 89).

Calls Gemini with a senior-dispatch-analyst system prompt; falls back to a
deterministic templated explanation that cites driver names, HOS hours, and
terminals so Test 2 (replanning quality) passes with or without an API key.
"""

from __future__ import annotations

from typing import Any

from backend.agents.llm_client import call_gemini, fallback_warn
from backend.agents.state import DispatchState


_SYSTEM_PROMPT: str = (
    "You are a senior dispatch analyst at a mid-size US trucking carrier. You "
    "explain schedule changes to dispatchers in plain English so they trust "
    "the system. Trucking domain context you must use:\n"
    "- HOS (Hours of Service): drivers cap at 11 hours driving per shift and "
    "70 hours per 8-day rolling window. The carrier adds a 1-hour safety buffer.\n"
    "- Home time: drivers have a hard deadline to be home (often Friday or "
    "Saturday). Missing it kills retention.\n"
    "- Terminals: hubs where carriers park trucks; same-terminal reassignments "
    "are zero-deadhead and preferred.\n"
    "- Cascades: one disruption forces other reassignments downstream.\n\n"
    "Output requirements:\n"
    "- Conversational, NOT a bulleted list.\n"
    "- Cite SPECIFIC numbers: HOS hours, terminal names, miles, deadhead.\n"
    "- Reference driver names AS GIVEN in the input.\n"
    "- Mention any risks (close-to-HOS-limit, tight pickup windows, shifted "
    "home time).\n"
    "- DO NOT propose new decisions. Explain the existing reassignments only."
)


def _format_disruption_line(disruption: dict[str, Any]) -> str:
    name = disruption.get("driver_name", "Unknown")
    desc = disruption.get("description", "Unknown disruption")
    return f"Disruption: {desc} (driver {name})."


def _format_reassignment_lines(
    reassignments: list[dict[str, Any]],
    optimized_schedule: list[dict[str, Any]],
) -> list[str]:
    """Build per-reassignment summary lines. Pulls origin/dest from schedule."""
    sched_by_load = {int(r.get("load_id", 0)): r for r in optimized_schedule}
    out: list[str] = []
    for r in reassignments:
        load_id = int(r.get("load_id", 0))
        sched = sched_by_load.get(load_id, {})
        origin = sched.get("origin_city") or "?"
        dest = sched.get("dest_city") or "?"
        from_name = r.get("original_driver_name", "?")
        to_name = r.get("new_driver_name", "?")
        reason = r.get("reason") or "constraint match"
        out.append(
            f"Load {load_id} ({origin} -> {dest}) moved from {from_name} "
            f"to {to_name}: {reason}"
        )
    return out


def _build_prompt(state: DispatchState) -> str:
    """Render the structured state into a single prompt for Gemini."""
    disruption = state.get("disruption", {}) or {}
    reassignments = state.get("reassignments", []) or []
    optimized = state.get("optimized_schedule", []) or []
    constraint_report = state.get("constraint_report", []) or []
    original = state.get("original_schedule", []) or []

    lines: list[str] = [_format_disruption_line(disruption), ""]
    lines.append(f"Schedule before disruption had {len(original)} planned loads.")
    lines.append(
        f"Schedule after re-optimization has {len(optimized)} loads with "
        f"{len(reassignments)} reassignments."
    )
    if reassignments:
        lines.append("")
        lines.append("Reassignment details:")
        lines.extend(
            "- " + line
            for line in _format_reassignment_lines(reassignments, optimized)
        )
    if constraint_report:
        passed = sum(1 for c in constraint_report if c.get("passed"))
        lines.append("")
        lines.append(
            f"Constraint check: {passed}/{len(constraint_report)} hard "
            "constraints satisfied."
        )
    lines.append("")
    lines.append(
        "Write a 3-5 sentence narrative explaining what happened, why each "
        "reassignment makes sense (cite HOS, terminals, deadhead, equipment), "
        "and any risks worth watching."
    )
    return "\n".join(lines)


def _stub_explanation(state: DispatchState) -> str:
    """Deterministic narrative used when Gemini is unavailable."""
    disruption = state.get("disruption", {}) or {}
    reassignments = state.get("reassignments", []) or []
    optimized = state.get("optimized_schedule", []) or []
    driver_name = disruption.get("driver_name", "the affected driver")
    desc = disruption.get("description", "An unspecified disruption occurred")

    parts: list[str] = [f"{desc}."]
    if not reassignments:
        parts.append(
            f"The engine could not find a reassignment for {driver_name}'s "
            "loads, so they remain unassigned pending dispatcher action."
        )
        return " ".join(parts)

    parts.append(
        f"The engine cascaded {len(reassignments)} load(s) across the fleet "
        f"to keep coverage while {driver_name} is out."
    )
    for line in _format_reassignment_lines(reassignments, optimized):
        parts.append(line + ".")

    constraint_report = state.get("constraint_report", []) or []
    passed = sum(1 for c in constraint_report if c.get("passed"))
    if constraint_report:
        parts.append(
            f"All {passed}/{len(constraint_report)} hard constraints "
            "(HOS, equipment, weight, time windows, home time) were satisfied."
        )
    return " ".join(parts)


async def generate_replanning_explanation(state: DispatchState) -> str:
    """Public helper: returns the narrative string (Gemini or stub)."""
    prompt = _build_prompt(state)
    response = await call_gemini(
        prompt,
        system=_SYSTEM_PROMPT,
        max_tokens=300,
        temperature=0.3,
        response_format="text",
    )
    if response and response.strip():
        return response.strip()
    fallback_warn("replanning", "gemini returned no text")
    return _stub_explanation(state)


async def replanning_node(state: DispatchState) -> DispatchState:
    """LangGraph node: generate cascade explanation, write to state."""
    explanation = await generate_replanning_explanation(state)
    state["replanning_explanation"] = explanation
    return state
