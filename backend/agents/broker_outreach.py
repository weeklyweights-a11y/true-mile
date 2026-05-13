"""Broker Outreach agent — generates broker email + negotiation memo.

Single Gemini call returns JSON ``{"email": "...", "negotiation": "..."}``;
the deterministic stub fallback covers the same ground so Tests 4 and 5 pass
without an API key.

Tier classification (spec line 187):
- ``posted_vs_market_pct >= 0`` -> ``"strong position"`` (accept; do not
  undercut).
- ``-30 < posted_vs_market_pct < -10`` -> ``"negotiate"`` (counter at market
  average).
- ``posted_vs_market_pct <= -30`` -> ``"walk away"`` (below carrier's
  ``minimum_rate_per_mile`` floor).

The negotiation memo enumerates the three required leverage points verbatim
(Gap A7 — spec line 186): ``"carrier reliability"``, ``"immediate driver
availability"``, ``"equipment match"``. The walk-away rate from
``carrier_settings.minimum_rate_per_mile`` is cited literally so Test 5 grep
matches.
"""

from __future__ import annotations

import json
from typing import Any

from backend.agents._data import fetch_carrier_settings
from backend.agents.llm_client import call_gemini, fallback_warn
from backend.agents.state import DispatchState


_SYSTEM_PROMPT: str = (
    "You are a senior dispatch coordinator drafting a broker outreach email "
    "and an internal negotiation memo for the dispatcher.\n\n"
    "Email rules:\n"
    "- 100-150 words MAX. No fluff.\n"
    "- Subject line implied (do not write 'Subject:').\n"
    "- Always cite carrier credentials: company, MC number, DOT number.\n"
    "- Always cite proposed rate, equipment type, pickup window, "
    "and contact promise.\n"
    "- Polite, professional, slightly direct.\n\n"
    "Negotiation memo rules (separate field, dispatcher-internal):\n"
    "- 3-5 sentences.\n"
    "- State posted-vs-market rate gap as a percentage.\n"
    "- Classify position as one of: 'strong position', 'negotiate', 'walk away'.\n"
    "- If 'negotiate', name the recommended counter-offer rate per mile.\n"
    "- Always cite the carrier's walk-away floor verbatim.\n"
    "- Always reference the three leverage points: carrier reliability, "
    "immediate driver availability, equipment match.\n\n"
    "Return STRICT JSON: {\"email\": \"...\", \"negotiation\": \"...\"}. "
    "No prose around the JSON. No markdown."
)


def _classify_tier(posted_vs_market_pct: float) -> str:
    """Map the posted-vs-market gap percentage onto a tier label."""
    if posted_vs_market_pct >= 0:
        return "strong position"
    if posted_vs_market_pct <= -30:
        return "walk away"
    return "negotiate"


def _build_inputs(state: DispatchState, settings: dict[str, Any]) -> dict[str, Any]:
    """Pre-compute every numeric used by both Gemini prompt and the stubs."""
    selected = state.get("selected_load") or {}
    load = selected.get("load", {})
    gap = selected.get("gap", {})
    market_briefs = state.get("market_briefs") or {}
    brief_key = f"{gap.get('driver_id')}_{gap.get('available_from')}"
    brief = market_briefs.get(brief_key, {})
    current_market = brief.get("current_market", {}) if brief else {}
    market_avg = float(current_market.get("avg_outbound_rate_per_mile", 0.0))
    posted = float(load.get("rate_per_mile", 0.0))
    if market_avg > 0:
        posted_vs_market_pct = (posted - market_avg) / market_avg * 100
    else:
        posted_vs_market_pct = 0.0
    walk_away = float(settings.get("minimum_rate_per_mile", 2.20))
    return {
        "selected_load_id": selected.get("load_board_id"),
        "load": load,
        "posted_rate_per_mile": posted,
        "market_avg_rate_per_mile": market_avg,
        "posted_vs_market_pct": posted_vs_market_pct,
        "walk_away_rate_per_mile": walk_away,
        "tier": _classify_tier(posted_vs_market_pct),
        "company_name": str(settings.get("company_name", "Meridian Freight Lines")),
        "mc_number": str(settings.get("mc_number", "MC-048737")),
        "dot_number": str(settings.get("dot_number", "DOT 3847291")),
        "broker_name": str(load.get("broker_name", "Broker")),
        "broker_email": str(load.get("broker_email", "")),
    }


def _build_prompt(payload: dict[str, Any]) -> str:
    """Render the structured payload into a human-readable prompt for Gemini."""
    load = payload["load"]
    return (
        f"Load to book: LB{payload['selected_load_id']}, "
        f"{load.get('origin_city')} -> {load.get('dest_city')}, "
        f"${load.get('rate'):.0f} (${payload['posted_rate_per_mile']:.2f}/mi), "
        f"{load.get('distance_miles', 0):.0f} miles, equipment "
        f"{load.get('equipment_required')}, pickup window "
        f"{load.get('pickup_window_start')} - {load.get('pickup_window_end')}, "
        f"weight {load.get('weight_lbs')} lbs.\n"
        f"Broker: {payload['broker_name']} <{payload['broker_email']}>.\n"
        f"Market avg outbound rate: ${payload['market_avg_rate_per_mile']:.2f}/mi. "
        f"Posted vs market: {payload['posted_vs_market_pct']:.1f}%. "
        f"Tier: {payload['tier']}. Walk-away floor: "
        f"${payload['walk_away_rate_per_mile']:.2f}/mi.\n"
        f"Carrier: {payload['company_name']} ({payload['mc_number']}, "
        f"{payload['dot_number']}).\n\n"
        "Write the broker email + negotiation memo per the rules. "
        "Memo must reference all three leverage points: carrier reliability, "
        "immediate driver availability, equipment match."
    )


def _parse_gemini_json(response: str) -> tuple[str, str] | None:
    """Pull ``email`` and ``negotiation`` strings from a Gemini JSON response."""
    try:
        data = json.loads(response)
    except json.JSONDecodeError:
        return None
    email = data.get("email")
    negotiation = data.get("negotiation")
    if not isinstance(email, str) or not isinstance(negotiation, str):
        return None
    return email.strip(), negotiation.strip()


def _stub_email(payload: dict[str, Any]) -> str:
    """Deterministic 100-150 word email referencing the carrier credentials."""
    load = payload["load"]
    return (
        f"Hello {payload['broker_name']},\n\n"
        f"This is dispatch at {payload['company_name']} ({payload['mc_number']}, "
        f"{payload['dot_number']}). We have an immediately available "
        f"{load.get('equipment_required')} driver positioned in "
        f"{load.get('origin_city')} and would like to cover LB"
        f"{payload['selected_load_id']} ({load.get('origin_city')} -> "
        f"{load.get('dest_city')}, "
        f"{load.get('distance_miles', 0):.0f} miles). "
        f"We can pick up within your "
        f"{load.get('pickup_window_start')} to {load.get('pickup_window_end')} "
        f"window at the posted ${load.get('rate'):.0f} "
        f"(${payload['posted_rate_per_mile']:.2f}/mi). Driver is HOS-clean and "
        f"equipment-matched at {load.get('weight_lbs')} lbs capacity. "
        f"Please confirm the BOL and we'll dispatch within the hour.\n\n"
        f"Thanks,\nDispatch — {payload['company_name']}"
    )


def _stub_negotiation(payload: dict[str, Any]) -> str:
    """Memo carrying tier, posted-vs-market %, leverage points, walk-away rate."""
    tier = payload["tier"]
    pct = payload["posted_vs_market_pct"]
    walk_away = payload["walk_away_rate_per_mile"]
    market_avg = payload["market_avg_rate_per_mile"]
    if tier == "negotiate":
        counter = max(market_avg, walk_away)
        action_line = (
            f"Counter-offer at ${counter:.2f}/mi (market average) since posted "
            f"is {pct:.1f}% below market."
        )
    elif tier == "walk away":
        action_line = (
            f"Walk away — posted is {pct:.1f}% below market and at or under our "
            f"${walk_away:.2f}/mi minimum."
        )
    else:
        action_line = (
            f"Strong position — posted is {pct:.1f}% above market; accept the "
            f"posted rate without undercutting."
        )
    return (
        f"Negotiation tier: {tier}. "
        f"{action_line} "
        f"Walk-away floor: ${walk_away:.2f}/mi minimum. "
        f"Leverage points to cite: carrier reliability, immediate driver "
        f"availability, equipment match."
    )


async def broker_outreach_node(state: DispatchState) -> DispatchState:
    """LangGraph node: populate broker_email + negotiation_strategy from selected_load."""
    selected = state.get("selected_load")
    if not selected:
        state["broker_email"] = ""
        state["negotiation_strategy"] = ""
        return state

    settings = await fetch_carrier_settings()
    payload = _build_inputs(state, settings)

    response = await call_gemini(
        _build_prompt(payload),
        system=_SYSTEM_PROMPT,
        max_tokens=1000, temperature=0.4, response_format="json",
    )
    parsed = _parse_gemini_json(response) if response else None
    if parsed:
        email, negotiation = parsed
    else:
        fallback_warn("broker_outreach", "gemini json parse failed or missing")
        email = _stub_email(payload)
        negotiation = _stub_negotiation(payload)

    state["broker_email"] = email
    state["negotiation_strategy"] = negotiation
    return state
