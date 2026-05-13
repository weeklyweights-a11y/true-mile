"""Decision Quality Scorer (Phase 4 Step 8).

Implements ``grade_decision`` — a deterministic A-F rubric over the load_scout
agent's selected_load relative to the rest of ``scored_loads``, the guardrail
results that fired, and the gap context. No LLM involvement: the grader is
pure-Python and produces the same letter for the same inputs every time.

Grade rubric (verbatim from PHASE_4_SPEC):

* **A** — selected has the top final_score, reasoning references the dominant
  scoring factor, and no warning-severity guardrails fired.
* **B** — score_gap <= 5, OR top score with only a ``rate_sanity`` warning.
* **C** — score_gap <= 10, OR top score with only a ``profitability_floor``
  warning.
* **D** — score_gap > 10, OR reasoning contradicts data (e.g. claims "high
  capacity" when the destination market.capacity_score < 5).
* **F** — any hard constraint slipped through (constraint_report has any
  ``passed=False``), OR the selected net_profit is negative AND a feasible
  alternative had positive net_profit.

The output dict shape is the same regardless of grade so callers can rely on
every key (``score_gap``, ``reasoning_quality``, ``factors_considered``,
``improvement_notes``) being present.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence


# Sub-score keys we recognize when picking the dominant factor for an A grade.
_SUB_SCORE_KEYS: tuple[str, ...] = (
    "market_positioning", "time_of_day", "deadhead_penalty",
    "mile_fairness", "rest_buffer",
)

# Lowercase reasoning keywords mapped to the sub-score they confirm.
_REASONING_KEYWORDS: dict[str, tuple[str, ...]] = {
    "market_positioning": ("capacity", "market", "destination"),
    "time_of_day": ("time", "early", "late", "delivery"),
    "deadhead_penalty": ("deadhead", "empty miles", "repositioning"),
    "mile_fairness": ("mile fairness", "weekly miles", "target miles"),
    "rest_buffer": ("rest", "buffer", "fatigue"),
}

# Per-spec floor for a sub-score to be flagged as "considered" by the agent.
_FACTOR_THRESHOLD = 5.0


def grade_decision(
    selected_load: Mapping[str, Any] | None,
    scored_loads: Sequence[Mapping[str, Any]],
    guardrail_results: Sequence[Mapping[str, Any]],
    gap: Mapping[str, Any] | None = None,
    *,
    factor_threshold: float = _FACTOR_THRESHOLD,
) -> dict[str, Any]:
    """Return the spec's A-F dict for one selected_load.

    ``selected_load`` may be ``None`` when the dispatcher rejected every
    recommendation (terminal reject path). In that case grade defaults to
    ``'F'`` because the agent could not surface a viable choice the
    dispatcher would accept.
    """
    if selected_load is None:
        return _default_result(
            "F",
            reasoning_quality="No load was selected for the dispatcher to act on.",
            improvement_notes=(
                "Agent exhausted recommendations without a dispatcher accept."
            ),
        )

    selected_score = _final_score_of(selected_load)
    top_score = _top_final_score(scored_loads, default=selected_score)
    score_gap = max(0.0, top_score - selected_score)

    reasoning = str(selected_load.get("reasoning", ""))
    reasoning_lower = reasoning.lower()
    sub_scores = _sub_scores_of(selected_load)
    factors_considered = _factors_considered(sub_scores, factor_threshold)
    dominant_factor, dominant_score = _dominant_factor(sub_scores)
    reasoning_cites_dominant = _mentions_factor(reasoning_lower, dominant_factor)
    contradiction = _reasoning_contradicts_data(
        reasoning_lower, selected_load, gap,
    )
    constraint_breach = _hard_constraint_breach(selected_load)
    feasible_unprofitable_swap = _negative_profit_with_feasible_alt(
        selected_load, scored_loads,
    )
    warnings = _filter_warnings(guardrail_results, scored_loads, selected_load)
    only_rate_warning = _is_only(warnings, {"rate_sanity"})
    only_profitability_warning = _is_only(warnings, {"profitability_floor"})
    has_warnings = len(warnings) > 0

    # F first — hard constraint or unprofitable + feasible alternative.
    if constraint_breach or feasible_unprofitable_swap:
        return {
            "grade": "F",
            "score_gap": round(score_gap, 2),
            "reasoning_quality": _reasoning_quality_label(
                grade="F",
                reasoning=reasoning,
                cites_dominant=reasoning_cites_dominant,
                contradiction=contradiction,
            ),
            "factors_considered": factors_considered,
            "improvement_notes": _improvement_for_f(
                constraint_breach, feasible_unprofitable_swap,
            ),
        }

    # A — top score, cites dominant factor, no warnings.
    if score_gap == 0 and reasoning_cites_dominant and not has_warnings:
        return {
            "grade": "A",
            "score_gap": 0.0,
            "reasoning_quality": _reasoning_quality_label(
                grade="A",
                reasoning=reasoning,
                cites_dominant=True,
                contradiction=False,
            ),
            "factors_considered": factors_considered,
            "improvement_notes": (
                "Top-ranked load with reasoning that cites "
                f"{dominant_factor} ({dominant_score:.0f}); zero warnings."
            ),
        }

    # B — score_gap <= 5 OR top with only a rate_sanity warning.
    if score_gap <= 5.0 or (score_gap == 0 and only_rate_warning):
        return {
            "grade": "B",
            "score_gap": round(score_gap, 2),
            "reasoning_quality": _reasoning_quality_label(
                grade="B",
                reasoning=reasoning,
                cites_dominant=reasoning_cites_dominant,
                contradiction=contradiction,
            ),
            "factors_considered": factors_considered,
            "improvement_notes": _improvement_for_b(
                score_gap, warnings, dominant_factor,
            ),
        }

    # C — score_gap <= 10 OR top with only a profitability_floor warning.
    if score_gap <= 10.0 or (score_gap == 0 and only_profitability_warning):
        return {
            "grade": "C",
            "score_gap": round(score_gap, 2),
            "reasoning_quality": _reasoning_quality_label(
                grade="C",
                reasoning=reasoning,
                cites_dominant=reasoning_cites_dominant,
                contradiction=contradiction,
            ),
            "factors_considered": factors_considered,
            "improvement_notes": _improvement_for_c(
                score_gap, warnings, dominant_factor,
            ),
        }

    # D — score_gap > 10 OR reasoning contradicts data.
    return {
        "grade": "D",
        "score_gap": round(score_gap, 2),
        "reasoning_quality": _reasoning_quality_label(
            grade="D",
            reasoning=reasoning,
            cites_dominant=reasoning_cites_dominant,
            contradiction=contradiction,
        ),
        "factors_considered": factors_considered,
        "improvement_notes": _improvement_for_d(
            score_gap, contradiction, dominant_factor,
        ),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _final_score_of(entry: Mapping[str, Any]) -> float:
    """Pull final_score from a scored_load / selected_load entry, default 0."""
    scoring = entry.get("scoring") or {}
    if isinstance(scoring, Mapping):
        return float(scoring.get("final_score", 0.0))
    return 0.0


def _sub_scores_of(entry: Mapping[str, Any]) -> dict[str, float]:
    """Return ``sub_scores`` dict (str->float); empty when missing."""
    scoring = entry.get("scoring") or {}
    sub = scoring.get("sub_scores") if isinstance(scoring, Mapping) else None
    if not isinstance(sub, Mapping):
        return {}
    out: dict[str, float] = {}
    for k, v in sub.items():
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def _net_profit_of(entry: Mapping[str, Any]) -> float | None:
    """Return ``scoring.net_profit`` as float, or ``None`` when not present."""
    scoring = entry.get("scoring") or {}
    if not isinstance(scoring, Mapping):
        return None
    if "net_profit" not in scoring:
        return None
    try:
        return float(scoring["net_profit"])
    except (TypeError, ValueError):
        return None


def _top_final_score(
    scored_loads: Sequence[Mapping[str, Any]], *, default: float,
) -> float:
    """Return the max final_score across ``scored_loads`` (or ``default``)."""
    scores = [_final_score_of(s) for s in scored_loads]
    return max(scores) if scores else default


def _factors_considered(
    sub_scores: Mapping[str, float], threshold: float,
) -> list[str]:
    """Return sub_score keys whose value >= ``threshold`` (preserves spec order)."""
    return [k for k in _SUB_SCORE_KEYS if float(sub_scores.get(k, 0.0)) >= threshold]


def _dominant_factor(sub_scores: Mapping[str, float]) -> tuple[str, float]:
    """Pick the highest-valued sub_score key (ties broken by spec order).

    Returns ``("", 0.0)`` when ``sub_scores`` is empty.
    """
    if not sub_scores:
        return "", 0.0
    best_key, best_val = "", -1.0
    for k in _SUB_SCORE_KEYS:
        v = float(sub_scores.get(k, 0.0))
        if v > best_val:
            best_key, best_val = k, v
    return best_key, max(0.0, best_val)


def _mentions_factor(reasoning_lower: str, factor_key: str) -> bool:
    """True when the reasoning text mentions any keyword tied to ``factor_key``."""
    if not reasoning_lower or not factor_key:
        return False
    keywords = _REASONING_KEYWORDS.get(factor_key, ())
    return any(kw in reasoning_lower for kw in keywords)


def _hard_constraint_breach(selected_load: Mapping[str, Any]) -> bool:
    """True when selected_load's constraint_report has any ``passed=False`` row."""
    constraint_report = selected_load.get("constraint_report") or []
    if not isinstance(constraint_report, Sequence):
        return False
    for row in constraint_report:
        if isinstance(row, Mapping) and row.get("passed") is False:
            return True
    return False


def _negative_profit_with_feasible_alt(
    selected_load: Mapping[str, Any],
    scored_loads: Sequence[Mapping[str, Any]],
) -> bool:
    """True when the selected load is unprofitable but a positive-profit alt exists.

    "Feasible" = the alt is in ``scored_loads`` (already passed G1/G5) and is
    distinct from the selected load.
    """
    selected_profit = _net_profit_of(selected_load)
    if selected_profit is None or selected_profit >= 0:
        return False
    selected_id = _load_id_of(selected_load)
    for alt in scored_loads:
        alt_id = _load_id_of(alt)
        if alt_id == selected_id:
            continue
        alt_profit = _net_profit_of(alt)
        if alt_profit is not None and alt_profit > 0:
            return True
    return False


def _load_id_of(entry: Mapping[str, Any]) -> int | None:
    """Return ``load_board_id`` if the entry has it; else ``load['id']``."""
    if "load_board_id" in entry:
        try:
            return int(entry["load_board_id"])
        except (TypeError, ValueError):
            return None
    load = entry.get("load")
    if isinstance(load, Mapping) and "id" in load:
        try:
            return int(load["id"])
        except (TypeError, ValueError):
            return None
    return None


def _filter_warnings(
    guardrail_results: Sequence[Mapping[str, Any]],
    scored_loads: Sequence[Mapping[str, Any]],
    selected_load: Mapping[str, Any],
) -> list[str]:
    """Return distinct warning-severity guardrail names that touched this flow.

    A "warning-severity" guardrail is one whose ``severity`` is ``minor`` or
    ``major`` (rate_sanity, profitability_floor, cascade_impact). Hard blocks
    don't show up here because the load_scout filters those before scoring.
    The selected_load's per-load warnings (attached to ``scoring.warnings``)
    are also folded in so a load that arrived via load_scout already
    carrying a rate_sanity warning gets credited.
    """
    names: list[str] = []
    for r in guardrail_results:
        if not isinstance(r, Mapping):
            continue
        severity = str(r.get("severity", ""))
        if severity in ("minor", "major"):
            name = str(r.get("name", "")).strip()
            if name and name not in names:
                names.append(name)
    scoring = selected_load.get("scoring") or {}
    if isinstance(scoring, Mapping):
        for w in scoring.get("warnings") or []:
            if not isinstance(w, Mapping):
                continue
            severity = str(w.get("severity", ""))
            if severity in ("minor", "major"):
                name = str(w.get("name", "")).strip()
                if name and name not in names:
                    names.append(name)
    return names


def _is_only(warnings: Sequence[str], allowed: set[str]) -> bool:
    """True when ``warnings`` is non-empty and is a subset of ``allowed``."""
    if not warnings:
        return False
    return set(warnings).issubset(allowed)


def _reasoning_contradicts_data(
    reasoning_lower: str,
    selected_load: Mapping[str, Any],
    gap: Mapping[str, Any] | None,
) -> bool:
    """Detect simple narrative-vs-data contradictions in the reasoning string.

    Spec example: agent's reasoning calls the destination "high capacity" but
    the underlying market entry's ``capacity_score`` is below 5.
    """
    if not reasoning_lower:
        return False
    high_phrases = ("high capacity", "high-capacity", "strong capacity")
    low_phrases = ("low capacity", "low-capacity", "weak capacity")
    capacity = _destination_capacity_score(selected_load, gap)
    if capacity is None:
        return False
    if any(p in reasoning_lower for p in high_phrases) and capacity < 5:
        return True
    if any(p in reasoning_lower for p in low_phrases) and capacity >= 7:
        return True
    return False


def _destination_capacity_score(
    selected_load: Mapping[str, Any],
    gap: Mapping[str, Any] | None,
) -> int | None:
    """Best-effort lookup of the destination market's capacity score."""
    scoring = selected_load.get("scoring") or {}
    if isinstance(scoring, Mapping):
        sub = scoring.get("sub_scores")
        if isinstance(sub, Mapping) and "market_positioning" in sub:
            try:
                return int(round(float(sub["market_positioning"]) / 10.0))
            except (TypeError, ValueError):
                pass
    if gap and "market_capacity_score" in gap:
        try:
            return int(gap["market_capacity_score"])
        except (TypeError, ValueError):
            return None
    return None


def _reasoning_quality_label(
    *,
    grade: str,
    reasoning: str,
    cites_dominant: bool,
    contradiction: bool,
) -> str:
    """Short verdict string included in every grade dict."""
    if not reasoning.strip():
        return "Reasoning text was empty or missing."
    if contradiction:
        return "Reasoning contradicts the destination market data."
    if grade == "A" and cites_dominant:
        return "Reasoning cites the dominant scoring factor cleanly."
    if cites_dominant:
        return "Reasoning references the dominant scoring factor."
    return "Reasoning is present but does not surface the top scoring factor."


def _improvement_for_f(
    constraint_breach: bool, feasible_unprofitable_swap: bool,
) -> str:
    """Notes for the F grade — most severe failure mode wins."""
    if constraint_breach:
        return (
            "Hard constraint slipped past G1 — recheck "
            "validate_hard_constraints wiring before recommending again."
        )
    if feasible_unprofitable_swap:
        return (
            "Selected load has negative net profit while a feasible "
            "alternative was profitable; tighten profitability gating."
        )
    return "Critical failure recorded; review the trace log."


def _improvement_for_b(
    score_gap: float,
    warnings: Sequence[str],
    dominant_factor: str,
) -> str:
    """Notes for the B grade — close to top, minor friction."""
    pieces = [f"Score gap {score_gap:.1f} <= 5 from the top option."]
    if warnings:
        pieces.append(f"Warnings flagged: {', '.join(sorted(set(warnings)))}.")
    if dominant_factor:
        pieces.append(f"Dominant factor still {dominant_factor}.")
    return " ".join(pieces)


def _improvement_for_c(
    score_gap: float,
    warnings: Sequence[str],
    dominant_factor: str,
) -> str:
    """Notes for the C grade — middle of the pack."""
    pieces = [
        f"Score gap {score_gap:.1f} <= 10; recommendation is acceptable but "
        "not the top option.",
    ]
    if warnings:
        pieces.append(f"Active warnings: {', '.join(sorted(set(warnings)))}.")
    if dominant_factor:
        pieces.append(
            f"Consider whether {dominant_factor} weight should rise."
        )
    return " ".join(pieces)


def _improvement_for_d(
    score_gap: float,
    contradiction: bool,
    dominant_factor: str,
) -> str:
    """Notes for the D grade — meaningfully worse than top or contradicted."""
    if contradiction:
        return (
            "Reasoning contradicts the destination market data; the agent's "
            "narrative drifted from the score breakdown."
        )
    pieces = [
        f"Score gap {score_gap:.1f} > 10; the agent picked a meaningfully "
        "worse load than the top option.",
    ]
    if dominant_factor:
        pieces.append(
            f"Top option likely won on {dominant_factor}; revisit weights."
        )
    return " ".join(pieces)


def _default_result(
    grade: str,
    *,
    reasoning_quality: str,
    improvement_notes: str,
) -> dict[str, Any]:
    """Stable shape used when there is no selected_load to grade."""
    return {
        "grade": grade,
        "score_gap": 0.0,
        "reasoning_quality": reasoning_quality,
        "factors_considered": [],
        "improvement_notes": improvement_notes,
    }
