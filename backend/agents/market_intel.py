"""Market Intelligence agent — structured per-gap briefs (no LLM).

Reads ``state.open_gaps`` (already enriched by ``apply_disruption_node`` with
``driver_name`` and ``gap_hours``). For each gap, looks up market_conditions
for the gap's current city, enumerates reachable destinations within the gap
duration via [backend/drive_times.py](backend/drive_times.py), and writes a
brief to ``state.market_briefs`` keyed by ``"{driver_id}_{available_from}"``.

Calling Gemini here would be wasteful: the data is already structured. The
intelligence is in how this brief is framed for downstream Load Scout and
Broker Outreach agents.

Recommendation thresholds (Gap A6 — spec line 111 inlined):
- ``capacity_score >= 7`` -> ``"high opportunity"``
- ``4 <= capacity_score <= 6`` -> ``"moderate opportunity"``
- ``capacity_score < 4`` -> ``"low opportunity - consider repositioning"``
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.agents.state import DispatchState
from backend.database import execute_query
from backend.drive_times import get_all_reachable_cities


# Recommendation tier thresholds (from spec line 111).
_HIGH_OPP_THRESHOLD: int = 7
_MODERATE_OPP_THRESHOLD: int = 4


def _classify_recommendation(capacity_score: int) -> str:
    """Map capacity score onto the spec's three opportunity tiers."""
    if capacity_score >= _HIGH_OPP_THRESHOLD:
        return "high opportunity"
    if capacity_score >= _MODERATE_OPP_THRESHOLD:
        return "moderate opportunity"
    return "low opportunity - consider repositioning"


def _compute_off_peak(now: datetime, peak_hours_end: str) -> bool:
    """Return True if ``now`` is after ``peak_hours_end`` (HH:MM format)."""
    try:
        end_hour, end_min = (int(x) for x in peak_hours_end.split(":"))
    except (ValueError, AttributeError):
        return False
    if now.hour > end_hour:
        return True
    if now.hour == end_hour and now.minute >= end_min:
        return True
    return False


def _build_current_market(
    market_row: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """Render a market_conditions row + current time into the ``current_market`` block."""
    is_off_peak = _compute_off_peak(now, market_row.get("peak_hours_end", "14:00"))
    return {
        "city": market_row.get("city"),
        "state": market_row.get("state"),
        "capacity_score": int(market_row.get("capacity_score", 0)),
        "avg_outbound_rate_per_mile": float(
            market_row.get("avg_outbound_rate_per_mile", 0.0)
        ),
        "avg_loads_available_daily": int(
            market_row.get("avg_loads_available_daily", 0)
        ),
        "peak_hours_start": market_row.get("peak_hours_start"),
        "peak_hours_end": market_row.get("peak_hours_end"),
        "is_off_peak": is_off_peak,
    }


def _enrich_destinations(
    reachable: list[dict[str, Any]],
    market_lookup: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach capacity_score + avg_rate from market_conditions to each destination."""
    out: list[dict[str, Any]] = []
    for r in reachable:
        key = (str(r["city"]), str(r["state"]))
        market = market_lookup.get(key)
        out.append({
            "city": r["city"],
            "state": r["state"],
            "hours": r["hours"],
            "miles": r["miles"],
            "capacity_score": (
                int(market["capacity_score"]) if market else None
            ),
            "avg_rate": (
                float(market["avg_outbound_rate_per_mile"]) if market else None
            ),
        })
    return out


async def _load_market_lookup() -> dict[tuple[str, str], dict[str, Any]]:
    """Index market_conditions rows by (city, state)."""
    rows = await execute_query("SELECT * FROM market_conditions")
    return {(str(r["city"]), str(r["state"])): dict(r) for r in rows}


def _gap_key(gap: dict[str, Any]) -> str:
    """Build the dictionary key used to lookup briefs by gap."""
    return f"{gap.get('driver_id')}_{gap.get('available_from')}"


def _brief_for_gap(
    gap: dict[str, Any],
    market_lookup: dict[tuple[str, str], dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    """Synthesize the full per-gap market brief dict."""
    city = str(gap.get("location_city") or gap.get("city") or "")
    state = str(gap.get("location_state") or gap.get("state") or "")
    market = market_lookup.get((city, state))
    gap_hours = float(gap.get("gap_hours", gap.get("gap_duration_hours", 24.0)))

    if market is None:
        return {
            "current_market": {
                "city": city, "state": state, "capacity_score": 0,
                "avg_outbound_rate_per_mile": 0.0,
                "avg_loads_available_daily": 0,
                "peak_hours_start": None, "peak_hours_end": None,
                "is_off_peak": False,
            },
            "reachable_destinations": [],
            "recommendation": "low opportunity - consider repositioning",
            "time_pressure_pct": 0,
        }

    current = _build_current_market(market, now)
    reachable = get_all_reachable_cities(city, state, max_hours=gap_hours)
    destinations = _enrich_destinations(reachable, market_lookup)
    capacity_score = int(market.get("capacity_score", 0))
    drop_pct = int(market.get("capacity_drop_after_peak_pct", 0))
    return {
        "current_market": current,
        "reachable_destinations": destinations,
        "recommendation": _classify_recommendation(capacity_score),
        "time_pressure_pct": drop_pct if current["is_off_peak"] else 0,
    }


async def market_intel_node(state: DispatchState) -> DispatchState:
    """LangGraph node: build per-gap briefs into ``state.market_briefs``."""
    open_gaps = state.get("open_gaps") or []
    if not open_gaps:
        state["market_briefs"] = {}
        return state

    market_lookup = await _load_market_lookup()
    now = datetime.now()
    briefs: dict[str, dict[str, Any]] = {}
    for gap in open_gaps:
        briefs[_gap_key(gap)] = _brief_for_gap(gap, market_lookup, now)
    state["market_briefs"] = briefs
    return state
