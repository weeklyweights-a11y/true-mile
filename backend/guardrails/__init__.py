"""Validation guardrails between engine, agents, and dispatcher (Phase 4).

The package exposes one shared shape (``GuardrailResult``) and one shared
helper (``_log_guardrail``) so each guardrail module can stay focused on its
own logic without re-implementing the trace-row plumbing or the cross-cutting
output keys.

``GuardrailResult`` is a ``TypedDict`` with ``total=False`` so each guardrail
can carry additional spec-named per-guardrail fields directly on the dict
(e.g. ``blocked_reasons`` for G1, ``warning`` + ``repositioning_recommendation``
for G2, ``below_market_pct`` + ``below_carrier_minimum`` for G3, ``conflicts``
+ ``alternative_suggestion`` for G4, ``earliest_arrival`` + ``buffer_minutes``
for G5). The frontend can read either the cross-cutting ``severity`` or the
guardrail-specific typed key — both stay in sync.

``_log_guardrail`` translates a result into a ``trace_log`` row under
``TraceComponent.GUARDRAIL`` with the appropriate event type
(``blocked`` / ``warning`` / ``completed``) and details payload.
"""

from __future__ import annotations

from typing import Any, TypedDict

from backend.models import TraceComponent, TraceEventType
from backend.tracer.trace_logger import log_trace


class GuardrailResult(TypedDict, total=False):
    """Cross-cutting + spec-named fields every guardrail emits.

    Required cross-cutting fields (always populated):
        - ``name``: stable guardrail id (``hard_constraints``,
          ``profitability_floor``, ``rate_sanity``, ``cascade_impact``,
          ``appointment_feasibility``).
        - ``passed``: ``True`` if the guardrail is satisfied; ``False`` if
          it should block / flag the load. ``None`` is reserved for G5
          when the route is not modeled (severity ``unknown``).
        - ``severity``: ``none`` / ``minor`` / ``major`` / ``block`` /
          ``unknown``.
        - ``message``: human-readable summary suitable for the dispatcher UI.

    Optional fields (per-guardrail, ``total=False`` allows omission):
        - G1: ``blocked_reasons``, ``checks_run``, ``checks_passed``,
              ``raw_results``.
        - G2: ``warning``, ``repositioning_recommendation``.
        - G3: ``below_market_pct``, ``below_carrier_minimum``.
        - G4: ``conflict_count``, ``conflicts``, ``alternative_suggestion``.
        - G5: ``earliest_arrival``, ``pickup_deadline``, ``buffer_minutes``,
              ``breakdown``.
    """

    # Cross-cutting (every guardrail populates these)
    name: str
    passed: bool | None
    severity: str
    message: str
    details: dict[str, Any]

    # G1 — Hard Constraint Validator
    blocked_reasons: list[str]
    checks_run: int
    checks_passed: int
    raw_results: list[Any]

    # G2 — Profitability Floor
    warning: bool
    repositioning_recommendation: dict[str, Any]

    # G3 — Rate Sanity
    below_market_pct: float
    below_carrier_minimum: bool

    # G4 — Cascade Impact
    conflict_count: int
    conflicts: list[str]
    alternative_suggestion: dict[str, Any] | None

    # G5 — Appointment Feasibility
    earliest_arrival: str
    pickup_deadline: str
    buffer_minutes: int
    breakdown: dict[str, Any]


def _event_type_for(result: GuardrailResult) -> TraceEventType:
    """Pick the trace event type that best summarizes a guardrail result.

    - ``severity == 'block'`` -> ``BLOCKED`` (G1, G5 fail).
    - ``severity == 'major'`` or ``severity == 'minor'`` -> ``WARNING``
      (G2 below-floor, G3 above threshold, G4 cascade conflicts).
    - ``severity == 'unknown'`` -> ``WARNING`` (G5 unmodeled route).
    - everything else -> ``COMPLETED`` (passing guardrail row).
    """
    severity = str(result.get("severity", "none"))
    if severity == "block":
        return TraceEventType.BLOCKED
    if severity in ("minor", "major", "unknown"):
        return TraceEventType.WARNING
    return TraceEventType.COMPLETED


async def _log_guardrail(
    name: str,
    result: GuardrailResult,
    disruption_id: int | None,
    *,
    extra_details: dict[str, Any] | None = None,
) -> int:
    """Emit a trace_log row under ``TraceComponent.GUARDRAIL``.

    ``name`` is the guardrail identifier (matches ``result['name']``); the
    helper takes it as a separate parameter so callers can pass an alias
    without mutating the result. Returns the ``lastrowid`` from the trace
    insert (or 0 on failure — log_trace itself is best-effort).
    """
    event_type = _event_type_for(result)
    message = str(result.get("message", f"{name} ran"))
    details = dict(result.get("details") or {})
    for key in (
        "name", "passed", "severity",
        "blocked_reasons", "checks_run", "checks_passed",
        "warning", "below_market_pct", "below_carrier_minimum",
        "conflict_count", "conflicts", "alternative_suggestion",
        "earliest_arrival", "pickup_deadline", "buffer_minutes",
        "breakdown", "repositioning_recommendation",
    ):
        if key in result:
            details[key] = result[key]
    if extra_details:
        details.update(extra_details)
    return await log_trace(
        TraceComponent.GUARDRAIL,
        event_type,
        message,
        disruption_id=disruption_id,
        details=details,
    )
