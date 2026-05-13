"""``DispatchState`` TypedDict — the central state object for the LangGraph flow.

Every node in [backend/agents/supervisor.py](backend/agents/supervisor.py) reads
fields it needs from this dict and writes its outputs back to it. The supervisor
persists the dict (as JSON) to ``disruption_log.dispatch_state_json`` at the
``await_approval`` gate so approve/reject/override endpoints can rehydrate and
resume.

The TypedDict uses ``total=False`` so partial state mid-flow is type-safe.
:func:`empty_state` returns a fully-populated default with sane empties for
every key — callers should always start from it rather than ``{}`` so node
implementations can use simple ``state["foo"]`` access without ``KeyError``.
"""

from __future__ import annotations

from typing import Any, TypedDict


class DispatchState(TypedDict, total=False):
    """All data flowing through the LangGraph supervisor for one disruption."""

    # Engine-level fields ------------------------------------------------------
    disruption: dict[str, Any]
    original_schedule: list[dict[str, Any]]
    optimized_schedule: list[dict[str, Any]]
    reassignments: list[dict[str, Any]]
    cascade_count: int
    constraint_report: list[dict[str, Any]]
    solve_status: str
    solve_time_ms: int
    open_gaps: list[dict[str, Any]]

    # Agent outputs ------------------------------------------------------------
    replanning_explanation: str
    market_briefs: dict[str, dict[str, Any]]
    scored_loads: list[dict[str, Any]]
    selected_load: dict[str, Any] | None
    rejected_load_ids: list[int]
    guardrail_results: list[dict[str, Any]]
    broker_email: str
    negotiation_strategy: str
    proactive_alerts: list[dict[str, Any]]

    # Observability + control flow --------------------------------------------
    trace_log: list[dict[str, Any]]
    approval_status: str
    override_details: dict[str, Any] | None
    disruption_id: int

    # Audit-pass-3 additions ---------------------------------------------------
    # Per-node failures captured by the ``_with_trace`` decorator (Gap A4).
    errors: list[dict[str, Any]]
    # Ordered list of agent component names that actually executed in this
    # flow (Gap A2). ``finalize_node`` iterates this when INSERTing
    # ``agent_decisions`` rows so the count is path-correct (4 / 3 / 1).
    agents_run: list[str]

    # Phase 4 grading (Step 11) — keyed by terminal action: approved /
    # override / reject. Each value is the dict returned by
    # ``backend.evals.quality_scorer.grade_decision``.
    decision_quality: dict[str, dict[str, Any]]


def empty_state() -> DispatchState:
    """Return a default DispatchState with every key initialized.

    Using empty containers / empty strings / ``None`` keeps node bodies free of
    ``setdefault`` boilerplate. ``approval_status`` starts as ``""`` (the
    supervisor flips it to ``pending`` at ``await_approval`` and to a terminal
    value inside ``finalize_node``).
    """
    return DispatchState(
        disruption={},
        original_schedule=[],
        optimized_schedule=[],
        reassignments=[],
        cascade_count=0,
        constraint_report=[],
        solve_status="",
        solve_time_ms=0,
        open_gaps=[],
        replanning_explanation="",
        market_briefs={},
        scored_loads=[],
        selected_load=None,
        rejected_load_ids=[],
        guardrail_results=[],
        broker_email="",
        negotiation_strategy="",
        proactive_alerts=[],
        trace_log=[],
        approval_status="",
        override_details=None,
        disruption_id=0,
        errors=[],
        agents_run=[],
        decision_quality={},
    )
