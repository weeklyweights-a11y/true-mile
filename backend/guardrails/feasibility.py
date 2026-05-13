"""G5 — Appointment Feasibility guardrail.

Verifies a driver can physically reach a load's pickup city BEFORE the
``pickup_window_end``, factoring in (conditional) ``rest_buffer_hours`` if
the driver "just completed a load".

Rest-buffer is conditional per spec line 151: only added when the driver
has either:

* a ``status='completed'`` schedule row whose ``completed_at`` is within
  ``rest_buffer_hours`` of ``current_time`` (truly "just delivered"), OR
* their latest ``status in {'planned', 'active'}`` row's
  ``delivery_time <= current_time + rest_buffer_hours`` (the engine's
  forward-projection equivalent — "current time effectively comes right
  after a load delivery").

If neither condition holds the driver is treated as already on rest /
fresh, and ``rest_buffer = 0``.

Trace events: spec line 171 says ``completed`` for pass / ``blocked`` for
fail. Unknown route returns ``severity='unknown'`` and surfaces as a
``WARNING`` trace.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from backend.drive_times import get_drive_time
from backend.guardrails import GuardrailResult


def check_appointment_feasibility(
    driver: Mapping[str, Any],
    load: Mapping[str, Any],
    settings: Mapping[str, Any],
    drive_times: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    current_time: datetime,
    schedule: Iterable[Mapping[str, Any]] | None = None,
) -> GuardrailResult:
    """Return G5 result: pass / fail / unknown with a full breakdown."""
    driver_name = str(driver.get("name", "?"))
    load_id = int(load.get("id", 0))
    origin_city = str(load.get("origin_city", ""))
    origin_state = str(load.get("origin_state", ""))
    current_city = str(driver.get("current_city", ""))
    current_state = str(driver.get("current_state", ""))

    pickup_deadline = _coerce_dt(load.get("pickup_window_end"))
    if pickup_deadline is None:
        pickup_deadline = _coerce_dt(load.get("pickup_time"))

    if (current_city, current_state) == (origin_city, origin_state):
        drive_hours = 0.0
    else:
        entry = drive_times.get(
            (current_city, current_state, origin_city, origin_state)
        )
        if entry is None:
            entry_lookup = get_drive_time(
                current_city, current_state, origin_city, origin_state,
            )
            drive_hours = float(entry_lookup["hours"]) if entry_lookup else None
        else:
            drive_hours = float(entry["hours"])

    if drive_hours is None:
        return GuardrailResult(
            name="appointment_feasibility",
            passed=None,
            severity="unknown",
            message=(
                f"Unable to determine feasibility for Driver {driver_name} "
                f"to Load LB{load_id}: route from {current_city} to "
                f"{origin_city} not in drive time database."
            ),
            details={
                "load_board_id": load_id,
                "current_city": current_city,
                "origin_city": origin_city,
            },
            buffer_minutes=0,
            breakdown={
                "drive_time_hours": None,
                "rest_buffer_hours": 0.0,
                "departure_time": current_time.isoformat(timespec="seconds"),
            },
        )

    rest_buffer = _conditional_rest_buffer(
        driver, settings, schedule, current_time,
    )
    departure = current_time + timedelta(hours=rest_buffer)
    earliest_arrival = departure + timedelta(hours=drive_hours)
    if pickup_deadline is None:
        pickup_deadline = earliest_arrival
    buffer_minutes = int(
        (pickup_deadline - earliest_arrival).total_seconds() / 60.0
    )
    passed = earliest_arrival <= pickup_deadline
    severity = "none" if passed else "block"

    if passed:
        message = (
            f"Feasible: Driver {driver_name} can reach {origin_city} pickup "
            f"by {earliest_arrival.isoformat(timespec='minutes')}. "
            f"Current location: {current_city}, {current_state}. "
            f"Drive time: {drive_hours:.1f} hours. "
            f"Rest buffer: {rest_buffer:.1f} hours. "
            f"Earliest departure: {departure.isoformat(timespec='minutes')}. "
            f"Pickup window closes: "
            f"{pickup_deadline.isoformat(timespec='minutes')}. "
            f"Buffer: {max(buffer_minutes, 0)} minutes to spare."
        )
    else:
        late_minutes = abs(buffer_minutes)
        message = (
            f"Not feasible: Driver {driver_name} cannot reach {origin_city} "
            f"pickup in time. Current location: {current_city}, "
            f"{current_state}. Drive time: {drive_hours:.1f} hours. "
            f"Rest buffer: {rest_buffer:.1f} hours. "
            f"Earliest arrival: {earliest_arrival.isoformat(timespec='minutes')}. "
            f"Pickup window closes: "
            f"{pickup_deadline.isoformat(timespec='minutes')}. "
            f"Would arrive {late_minutes} minutes late."
        )

    return GuardrailResult(
        name="appointment_feasibility",
        passed=passed,
        severity=severity,
        message=message,
        details={
            "load_board_id": load_id,
            "driver_id": int(driver.get("id", 0)),
        },
        earliest_arrival=earliest_arrival.isoformat(timespec="seconds"),
        pickup_deadline=pickup_deadline.isoformat(timespec="seconds"),
        buffer_minutes=buffer_minutes,
        breakdown={
            "drive_time_hours": drive_hours,
            "rest_buffer_hours": rest_buffer,
            "departure_time": departure.isoformat(timespec="seconds"),
        },
    )


def _conditional_rest_buffer(
    driver: Mapping[str, Any],
    settings: Mapping[str, Any],
    schedule: Iterable[Mapping[str, Any]] | None,
    current_time: datetime,
) -> float:
    """Return ``rest_buffer_hours`` only if the driver "just completed a load".

    Two trigger conditions:

    1. Any row with ``status='completed'`` whose ``completed_at`` is within
       ``rest_buffer_hours`` of ``current_time`` (true "just delivered").
    2. The latest ``planned`` / ``active`` row whose ``delivery_time``
       falls within ``rest_buffer_hours`` of ``current_time`` (the engine's
       projected-time-line equivalent — current_time has effectively
       advanced to right after a delivery).

    Otherwise returns ``0.0`` so a fresh / on-rest driver isn't penalized.
    """
    rest_setting = float(settings.get("rest_buffer_hours", 2.0))
    if rest_setting <= 0 or schedule is None:
        return 0.0
    driver_id = int(driver.get("id", 0))
    window_start = current_time - timedelta(hours=rest_setting)
    window_end = current_time + timedelta(hours=rest_setting)
    latest_planned: datetime | None = None

    for row in schedule:
        if int(row.get("driver_id", -1)) != driver_id:
            continue
        status = str(row.get("status", ""))
        if status == "completed":
            completed_at = _coerce_dt(row.get("completed_at"))
            if completed_at and window_start <= completed_at <= current_time:
                return rest_setting
        elif status in ("planned", "active"):
            delivery = _coerce_dt(row.get("delivery_time"))
            if delivery is None:
                continue
            if latest_planned is None or delivery > latest_planned:
                latest_planned = delivery

    if (
        latest_planned is not None
        and window_start <= latest_planned <= window_end
    ):
        return rest_setting
    return 0.0


def _coerce_dt(value: Any) -> datetime | None:
    """Accept ISO-8601 strings or datetime objects from sqlite rows."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None
