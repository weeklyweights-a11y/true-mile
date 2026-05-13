"""Static drive-time lookup table for the demo's 24-city network.

The matrix is symmetric: each route is declared once in ``_BASE_ROUTES`` and
``DRIVE_TIMES`` is built with both directions populated so callers can ask in
either order. Values come from docs/PHASE_1_SPEC.md Step 5 — interstate
estimates, not real-time routing. ``get_drive_time`` returns ``None`` for any
unmodeled pair so callers know the route is impractical (>1500mi or rare lane).

Why a dict and not an external API: the demo is fully offline-runnable, the
network is small, and deterministic fixtures keep evals reproducible.
"""

from __future__ import annotations

from typing import Optional, TypedDict


class DriveTime(TypedDict):
    """Drive-time entry: ``hours`` is float, ``miles`` is integer."""

    hours: float
    miles: int


CityKey = tuple[str, str, str, str]


_BASE_ROUTES: tuple[tuple[str, str, str, str, float, int], ...] = (
    # Dallas hub
    ("Dallas", "TX", "Houston", "TX", 4.5, 240),
    ("Dallas", "TX", "Memphis", "TN", 7.5, 450),
    ("Dallas", "TX", "Oklahoma City", "OK", 3.5, 205),
    ("Dallas", "TX", "San Antonio", "TX", 4.5, 275),
    ("Dallas", "TX", "El Paso", "TX", 9.5, 635),
    ("Dallas", "TX", "Albuquerque", "NM", 10.0, 650),
    ("Dallas", "TX", "Little Rock", "AR", 5.0, 320),
    # Chicago hub
    ("Chicago", "IL", "Indianapolis", "IN", 3.5, 180),
    ("Chicago", "IL", "Memphis", "TN", 8.5, 530),
    ("Chicago", "IL", "St. Louis", "MO", 5.0, 300),
    ("Chicago", "IL", "Kansas City", "MO", 8.0, 530),
    ("Chicago", "IL", "Nashville", "TN", 7.5, 470),
    ("Chicago", "IL", "Omaha", "NE", 7.5, 470),
    # Denver hub
    ("Denver", "CO", "Salt Lake City", "UT", 8.0, 525),
    ("Denver", "CO", "Kansas City", "MO", 9.0, 605),
    ("Denver", "CO", "Albuquerque", "NM", 6.5, 450),
    ("Denver", "CO", "Omaha", "NE", 8.5, 540),
    ("Denver", "CO", "Boise", "ID", 12.0, 830),
    # Atlanta hub
    ("Atlanta", "GA", "Nashville", "TN", 4.0, 250),
    ("Atlanta", "GA", "Memphis", "TN", 6.0, 385),
    ("Atlanta", "GA", "Jacksonville", "FL", 5.5, 345),
    # Memphis hub
    ("Memphis", "TN", "Nashville", "TN", 3.5, 210),
    ("Memphis", "TN", "Little Rock", "AR", 2.5, 135),
    ("Memphis", "TN", "Jackson", "MS", 3.5, 210),
    ("Memphis", "TN", "St. Louis", "MO", 5.0, 285),
    # Phoenix / west
    ("Phoenix", "AZ", "Los Angeles", "CA", 6.0, 370),
    ("Phoenix", "AZ", "Albuquerque", "NM", 6.5, 420),
    ("Phoenix", "AZ", "El Paso", "TX", 5.5, 430),
    ("Los Angeles", "CA", "Portland", "OR", 15.0, 960),
    ("Los Angeles", "CA", "Reno", "NV", 7.5, 465),
    ("Salt Lake City", "UT", "Boise", "ID", 5.0, 340),
    ("Salt Lake City", "UT", "Reno", "NV", 8.0, 520),
    ("Portland", "OR", "Boise", "ID", 7.0, 430),
    ("Portland", "OR", "Reno", "NV", 9.0, 580),
    # Houston hub
    ("Houston", "TX", "San Antonio", "TX", 3.0, 200),
    ("Houston", "TX", "Memphis", "TN", 9.5, 580),
    # Kansas City hub
    ("Kansas City", "MO", "Omaha", "NE", 3.0, 190),
    ("Kansas City", "MO", "St. Louis", "MO", 4.0, 250),
    ("Kansas City", "MO", "Tulsa", "OK", 4.0, 250),
    ("Kansas City", "MO", "Oklahoma City", "OK", 5.5, 350),
    # Oklahoma corridors
    ("Oklahoma City", "OK", "Tulsa", "OK", 1.5, 105),
    ("Oklahoma City", "OK", "Little Rock", "AR", 5.0, 340),
    # Nashville / Indianapolis
    ("Nashville", "TN", "Indianapolis", "IN", 4.5, 290),
    ("Nashville", "TN", "St. Louis", "MO", 5.0, 310),
    ("Indianapolis", "IN", "St. Louis", "MO", 4.0, 240),
    # Additional corridors required by load board entries (LB2/LB3/LB12/LB13/LB18)
    ("Denver", "CO", "Phoenix", "AZ", 10.0, 600),
    ("Denver", "CO", "Dallas", "TX", 12.5, 780),
    ("Jackson", "MS", "Little Rock", "AR", 3.5, 220),
    ("Jackson", "MS", "Tulsa", "OK", 7.5, 480),
    ("Houston", "TX", "El Paso", "TX", 11.0, 745),
)


def _build_drive_time_table() -> dict[CityKey, DriveTime]:
    """Materialize a symmetric lookup from one-direction ``_BASE_ROUTES``."""
    table: dict[CityKey, DriveTime] = {}
    for origin_city, origin_state, dest_city, dest_state, hours, miles in _BASE_ROUTES:
        entry: DriveTime = {"hours": hours, "miles": miles}
        table[(origin_city, origin_state, dest_city, dest_state)] = entry
        table[(dest_city, dest_state, origin_city, origin_state)] = entry
    return table


DRIVE_TIMES: dict[CityKey, DriveTime] = _build_drive_time_table()


def get_drive_time(
    origin_city: str,
    origin_state: str,
    dest_city: str,
    dest_state: str,
) -> Optional[DriveTime]:
    """Return drive time/distance between two cities or ``None`` if unmodeled.

    The lookup is direction-agnostic because :data:`DRIVE_TIMES` is built
    symmetric. Same origin and destination returns ``None`` (not a real trip).
    """
    if (origin_city, origin_state) == (dest_city, dest_state):
        return None
    return DRIVE_TIMES.get((origin_city, origin_state, dest_city, dest_state))


def get_all_reachable_cities(
    city: str, state: str, max_hours: float
) -> list[dict[str, object]]:
    """Return every modeled destination reachable from ``(city, state)``.

    Each entry is ``{"city": str, "state": str, "hours": float, "miles": int}``.
    Sorted by drive time ascending. Used by agents to enumerate practical next
    moves for a driver in Phase 3.
    """
    reachable: list[dict[str, object]] = []
    for (oc, os_, dc, ds), entry in DRIVE_TIMES.items():
        if (oc, os_) != (city, state):
            continue
        if entry["hours"] > max_hours:
            continue
        reachable.append(
            {"city": dc, "state": ds, "hours": entry["hours"], "miles": entry["miles"]}
        )
    reachable.sort(key=lambda r: r["hours"])
    return reachable
