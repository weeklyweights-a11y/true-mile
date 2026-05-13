"""G1 — Hard Constraint Validator.

Wraps :func:`backend.optimizer.constraints.check_all_hard_constraints` so the
seven federally-mandated / carrier-policy checks (HOS driving, HOS rolling,
equipment match, weight capacity, pickup time window, home time deadline,
single assignment) flow through a single guardrail entry-point that can:

* Be called from inside ``load_scout._filter_and_score`` to filter
  load_board entries BEFORE scoring.
* Be called as a direct unit test (TC7, TC8) without going through the
  supervisor.
* Emit a single ``BLOCKED`` trace row per blocked load with the spec-mandated
  template ``"Guardrail BLOCKED Load LB{id} {origin}->{dest} for Driver
  {name}: {constraint_name} - {explanation}"``.

The wrapper preserves the seven ``ConstraintResult`` rows under the
``raw_results`` key — the existing Phase 3 ``scored_load['constraint_report']``
shape (consumed by ``FeasibleLoadResponse`` and ``ScoredLoadResponse``)
depends on this list staying available.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

from backend.guardrails import GuardrailResult, _log_guardrail
from backend.optimizer.constraints import (
    ConstraintResult,
    check_all_hard_constraints,
)


def validate_hard_constraints(
    driver: Mapping[str, Any],
    truck: Mapping[str, Any],
    load: Mapping[str, Any],
    settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    schedule: Iterable[Mapping[str, Any]],
    current_time: datetime,
) -> GuardrailResult:
    """Run all 7 hard constraint checks; return a structured ``GuardrailResult``.

    The signature carries ``truck``, ``schedule``, and ``current_time`` even
    though the spec lists only ``driver`` / ``load`` / ``settings`` /
    ``drive_times`` — the underlying engine checks REQUIRE them and skipping
    any one would make the wrapper produce different results from the engine
    itself, which is exactly what we are trying to avoid.

    The returned dict carries:

    * ``passed``: ``True`` only if every one of the 7 checks passes.
    * ``blocked_reasons``: a list of ``"{constraint_name}: {explanation}"``
      strings for the failing checks (empty when ``passed=True``).
    * ``checks_run`` / ``checks_passed``: counts so the dispatcher UI can
      render "6/7 passed" without re-counting.
    * ``raw_results``: the seven ``ConstraintResult`` rows in spec order.
      Required so ``load_scout`` can copy them into
      ``scored_entry['constraint_report']`` and Phase 3 endpoints stay
      schema-compatible.
    * ``severity``: ``'block'`` if any check failed, else ``'none'``.
    """
    schedule_list = list(schedule)
    results: list[ConstraintResult] = check_all_hard_constraints(
        driver, truck, load, settings, drive_times, schedule_list, current_time,
    )

    failed = [r for r in results if not r.passed]
    blocked_reasons = [
        f"{r.constraint_name}: {r.explanation}" for r in failed
    ]
    passed = len(failed) == 0
    severity = "none" if passed else "block"

    if passed:
        message = (
            f"All {len(results)} hard constraints passed for Load "
            f"LB{int(load.get('id', 0))}."
        )
    else:
        first = failed[0]
        message = (
            f"Load LB{int(load.get('id', 0))} blocked by "
            f"{first.constraint_name}: {first.explanation}"
        )

    return GuardrailResult(
        name="hard_constraints",
        passed=passed,
        severity=severity,
        message=message,
        details={
            "load_board_id": int(load.get("id", 0)),
            "driver_id": int(driver.get("id", 0)),
        },
        blocked_reasons=blocked_reasons,
        checks_run=len(results),
        checks_passed=len(results) - len(failed),
        raw_results=results,
    )


async def log_blocked_load(
    result: GuardrailResult,
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    disruption_id: int | None,
) -> None:
    """Emit one ``BLOCKED`` trace row per blocked load using the spec template.

    Spec template (verbatim): ``"Guardrail BLOCKED Load LB{id} {origin}->{dest}
    for Driver {name}: {constraint_name} - {explanation}"``. We use the FIRST
    failing constraint so the headline message stays single-line; the full
    list is in the ``blocked_reasons`` detail key.

    No-ops when the result is passing or when no ``disruption_id`` was
    supplied (direct-unit-test path).
    """
    if result.get("passed") or disruption_id is None:
        return
    raw_results: list[ConstraintResult] = list(result.get("raw_results", []))
    failed = next((r for r in raw_results if not r.passed), None)
    if failed is None:
        return
    message = (
        f"Guardrail BLOCKED Load LB{int(load.get('id', 0))} "
        f"{load.get('origin_city', '?')}->{load.get('dest_city', '?')} "
        f"for Driver {driver.get('name', '?')}: "
        f"{failed.constraint_name} - {failed.explanation}"
    )
    blocked_payload: GuardrailResult = GuardrailResult(
        name="hard_constraints",
        passed=False,
        severity="block",
        message=message,
        details={
            "load_board_id": int(load.get("id", 0)),
            "constraint_name": failed.constraint_name,
            "explanation": failed.explanation,
            "driver_id": int(driver.get("id", 0)),
            "driver_name": str(driver.get("name", "")),
        },
        blocked_reasons=list(result.get("blocked_reasons", [])),
        checks_run=int(result.get("checks_run", len(raw_results))),
        checks_passed=int(result.get("checks_passed", 0)),
    )
    await _log_guardrail("hard_constraints", blocked_payload, disruption_id)
