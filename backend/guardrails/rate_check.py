"""G3 — Rate Sanity Check guardrail.

Compares a load's ``rate_per_mile`` to its origin market's
``avg_outbound_rate_per_mile`` from ``market_conditions`` and to the carrier's
absolute floor (``minimum_rate_per_mile``). NEVER blocks a load — only flags
informational warnings the dispatcher sees alongside the scoring breakdown.

Two thresholds:

1. ``rate_sanity_threshold_pct`` (default 30): if the load is more than this
   percentage below the market average, severity flips to ``major``.
2. ``minimum_rate_per_mile`` (default 2.20): if the load is below the
   carrier's absolute minimum, ``below_carrier_minimum=True`` is set; the
   message recommends skipping or aggressive negotiation. The flag is
   informational because the dispatcher might still want the load (broker
   relationship, repositioning value, etc.).

Two literal templates per spec line 88+90:

* Within threshold: ``"Warning: Load LB{id} {origin}->{dest} pays
  ${rpm}/mile but average {origin} outbound rate is ${market}/mile
  ({pct}% below market). This is within the {thresh}% threshold —
  proceed with caution."``
* Above threshold: ``"Warning: Load LB{id} {origin}->{dest} pays
  ${rpm}/mile but average {origin} outbound rate is ${market}/mile
  ({pct}% below market, exceeds {thresh}% threshold). This load is
  significantly below market rate — likely a lowball broker offer.
  Recommend skipping or negotiating aggressively."``
"""

from __future__ import annotations

from typing import Any, Mapping

from backend.guardrails import GuardrailResult


def check_rate_sanity(
    load: Mapping[str, Any],
    market_origin: Mapping[str, Any] | None,
    settings: Mapping[str, Any],
) -> GuardrailResult:
    """Flag load rate against market average + carrier minimum (never blocks).

    ``market_origin`` is the ``market_conditions`` row for the load's ORIGIN
    city — NOT the destination. If the origin isn't modeled, the guardrail
    returns ``passed=True`` with severity ``none`` (we can't make a comparison
    so we don't penalize the load).
    """
    rpm = float(load.get("rate_per_mile", 0.0))
    minimum = float(settings.get("minimum_rate_per_mile", 2.20))
    threshold_pct = float(settings.get("rate_sanity_threshold_pct", 30))
    load_id = int(load.get("id", 0))
    origin_city = str(load.get("origin_city", "?"))
    dest_city = str(load.get("dest_city", "?"))

    below_carrier_minimum = rpm < minimum
    market_rpm = (
        float(market_origin["avg_outbound_rate_per_mile"])
        if market_origin else 0.0
    )

    if market_rpm <= 0:
        if below_carrier_minimum:
            return GuardrailResult(
                name="rate_sanity",
                passed=False,
                severity="major",
                message=(
                    f"Load rate ${rpm:.2f}/mile is below carrier minimum "
                    f"of ${minimum:.2f}/mile. This load would lose money."
                ),
                details={
                    "load_board_id": load_id,
                    "rate_per_mile": rpm,
                    "minimum_rate_per_mile": minimum,
                },
                below_market_pct=0.0,
                below_carrier_minimum=True,
            )
        return GuardrailResult(
            name="rate_sanity",
            passed=True,
            severity="none",
            message=(
                f"Origin market {origin_city} has no avg-rate baseline; "
                f"rate ${rpm:.2f}/mile passes carrier minimum check."
            ),
            details={"load_board_id": load_id, "rate_per_mile": rpm},
            below_market_pct=0.0,
            below_carrier_minimum=False,
        )

    pct_below = max(0.0, (market_rpm - rpm) / market_rpm * 100.0)

    within_threshold = pct_below <= threshold_pct
    passed = within_threshold and not below_carrier_minimum

    if below_carrier_minimum:
        message = (
            f"Load rate ${rpm:.2f}/mile is below carrier minimum of "
            f"${minimum:.2f}/mile. This load would lose money."
        )
        severity = "major"
    elif within_threshold:
        message = (
            f"Warning: Load LB{load_id} {origin_city}->{dest_city} pays "
            f"${rpm:.2f}/mile but average {origin_city} outbound rate is "
            f"${market_rpm:.2f}/mile ({pct_below:.0f}% below market). "
            f"This is within the {threshold_pct:.0f}% threshold — "
            f"proceed with caution."
        )
        severity = "minor" if pct_below > 0 else "none"
    else:
        message = (
            f"Warning: Load LB{load_id} {origin_city}->{dest_city} pays "
            f"${rpm:.2f}/mile but average {origin_city} outbound rate is "
            f"${market_rpm:.2f}/mile ({pct_below:.0f}% below market, "
            f"exceeds {threshold_pct:.0f}% threshold). This load is "
            f"significantly below market rate — likely a lowball broker "
            f"offer. Recommend skipping or negotiating aggressively."
        )
        severity = "major"

    return GuardrailResult(
        name="rate_sanity",
        passed=passed,
        severity=severity,
        message=message,
        details={
            "load_board_id": load_id,
            "rate_per_mile": rpm,
            "market_avg_rate_per_mile": market_rpm,
            "minimum_rate_per_mile": minimum,
            "threshold_pct": threshold_pct,
        },
        below_market_pct=pct_below,
        below_carrier_minimum=below_carrier_minimum,
    )
