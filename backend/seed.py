"""Idempotent seed-data loaders for the Phase 1 SQLite database.

Every loader function checks whether its target table already has rows; if so,
it returns immediately. This means ``seed_all`` is safe to call on every
application startup. The exact values come from docs/PHASE_1_SPEC.md and are
intentionally deterministic so the demo behaves identically across runs.

Schedule-related datetimes are computed relative to the Monday of the current
week so the demo always shows "this week's plan" no matter when the app is
started. This is the only intentional non-determinism in the seed.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from backend.database import (
    execute_many,
    execute_query,
    execute_write,
    table_is_empty,
)


MARKET_CONDITIONS_SEED: tuple[tuple[str, str, int, float, int, str, str, int], ...] = (
    # High-capacity hubs (capacity_score 8-10)
    ("Dallas", "TX", 10, 2.45, 85, "05:00", "13:00", 35),
    ("Chicago", "IL", 9, 2.35, 78, "06:00", "14:00", 30),
    ("Atlanta", "GA", 9, 2.30, 72, "06:00", "14:00", 30),
    ("Memphis", "TN", 8, 2.25, 55, "05:00", "13:00", 35),
    ("Los Angeles", "CA", 9, 2.55, 80, "06:00", "14:00", 25),
    ("Houston", "TX", 8, 2.40, 60, "05:00", "13:00", 35),
    # Medium-capacity markets (capacity_score 5-7)
    ("Denver", "CO", 6, 2.35, 28, "06:00", "12:00", 40),
    ("Nashville", "TN", 7, 2.20, 35, "06:00", "13:00", 30),
    ("Indianapolis", "IN", 6, 2.15, 25, "06:00", "13:00", 35),
    ("Kansas City", "MO", 6, 2.20, 27, "06:00", "12:00", 40),
    ("St. Louis", "MO", 6, 2.15, 24, "06:00", "13:00", 35),
    ("Portland", "OR", 5, 2.45, 18, "07:00", "13:00", 45),
    ("Phoenix", "AZ", 5, 2.30, 20, "06:00", "12:00", 40),
    ("San Antonio", "TX", 6, 2.30, 22, "06:00", "13:00", 35),
    # Low-capacity destinations (capacity_score 1-4)
    ("Boise", "ID", 3, 2.50, 6, "07:00", "11:00", 55),
    ("Reno", "NV", 3, 2.45, 5, "07:00", "11:00", 55),
    ("Albuquerque", "NM", 4, 2.35, 8, "06:00", "12:00", 50),
    ("El Paso", "TX", 3, 2.40, 7, "06:00", "11:00", 50),
    ("Omaha", "NE", 4, 2.10, 10, "06:00", "12:00", 45),
    ("Little Rock", "AR", 3, 2.05, 6, "06:00", "11:00", 50),
    ("Jackson", "MS", 2, 2.00, 4, "06:00", "11:00", 55),
    ("Tulsa", "OK", 4, 2.15, 9, "06:00", "12:00", 45),
    ("Oklahoma City", "OK", 5, 2.20, 14, "06:00", "12:00", 40),
    ("Salt Lake City", "UT", 4, 2.40, 10, "07:00", "12:00", 50),
)


LOADS_SEED: tuple[dict[str, object], ...] = (
    # Monday loads
    {
        "load_type": "dedicated", "driver_id": 1,
        "origin": ("Denver", "CO"), "dest": ("Salt Lake City", "UT"),
        "pickup": (0, 8, 0), "delivery": (0, 16, 0),
        "rate": 3200.0, "rate_per_mile": 2.58, "distance_miles": 525.0,
        "weight_lbs": 38000, "equipment": "reefer",
        "broker_name": "Alpine Logistics", "broker_email": "alpine@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    {
        "load_type": "dedicated", "driver_id": 3,
        "origin": ("Dallas", "TX"), "dest": ("Houston", "TX"),
        "pickup": (0, 7, 0), "delivery": (0, 12, 0),
        "rate": 1400.0, "rate_per_mile": 2.50, "distance_miles": 240.0,
        "weight_lbs": 32000, "equipment": "dry_van",
        "broker_name": "Lone Star Freight", "broker_email": "lonestar@broker.com",
        "estimated_dwell_hours": 1.5,
    },
    {
        "load_type": "dedicated", "driver_id": 4,
        "origin": ("Memphis", "TN"), "dest": ("Nashville", "TN"),
        "pickup": (0, 6, 0), "delivery": (0, 10, 0),
        "rate": 1100.0, "rate_per_mile": 2.35, "distance_miles": 210.0,
        "weight_lbs": 28000, "equipment": "reefer",
        "broker_name": "River City Transport", "broker_email": "rivercity@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    {
        "load_type": "spot", "driver_id": 5,
        "origin": ("Chicago", "IL"), "dest": ("Indianapolis", "IN"),
        "pickup": (0, 9, 0), "delivery": (0, 13, 0),
        "rate": 950.0, "rate_per_mile": 2.40, "distance_miles": 180.0,
        "weight_lbs": 25000, "equipment": "dry_van",
        "broker_name": "Midwest Movers", "broker_email": "midwest@broker.com",
        "estimated_dwell_hours": 1.5,
    },
    # Tuesday loads
    {
        "load_type": "dedicated", "driver_id": 1,
        "origin": ("Salt Lake City", "UT"), "dest": ("Denver", "CO"),
        "pickup": (1, 8, 0), "delivery": (1, 16, 0),
        "rate": 3100.0, "rate_per_mile": 2.52, "distance_miles": 525.0,
        "weight_lbs": 36000, "equipment": "reefer",
        "broker_name": "Alpine Logistics", "broker_email": "alpine@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    {
        "load_type": "spot", "driver_id": 6,
        "origin": ("Atlanta", "GA"), "dest": ("Memphis", "TN"),
        "pickup": (1, 6, 0), "delivery": (1, 12, 30),
        "rate": 2200.0, "rate_per_mile": 2.45, "distance_miles": 385.0,
        "weight_lbs": 30000, "equipment": "reefer",
        "broker_name": "Southern Freight Co", "broker_email": "southern@broker.com",
        "estimated_dwell_hours": 2.5,
    },
    {
        "load_type": "dedicated", "driver_id": 8,
        "origin": ("Nashville", "TN"), "dest": ("St. Louis", "MO"),
        "pickup": (1, 7, 0), "delivery": (1, 12, 30),
        "rate": 1600.0, "rate_per_mile": 2.30, "distance_miles": 310.0,
        "weight_lbs": 34000, "equipment": "dry_van",
        "broker_name": "Gateway Shipping", "broker_email": "gateway@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    # Wednesday loads
    {
        "load_type": "dedicated", "driver_id": 1,
        "origin": ("Denver", "CO"), "dest": ("Albuquerque", "NM"),
        "pickup": (2, 7, 0), "delivery": (2, 14, 0),
        "rate": 2800.0, "rate_per_mile": 2.65, "distance_miles": 450.0,
        "weight_lbs": 40000, "equipment": "reefer",
        "broker_name": "Mesa Freight", "broker_email": "mesa@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    {
        "load_type": "spot", "driver_id": 3,
        "origin": ("Houston", "TX"), "dest": ("Dallas", "TX"),
        "pickup": (2, 8, 0), "delivery": (2, 13, 0),
        "rate": 1350.0, "rate_per_mile": 2.42, "distance_miles": 240.0,
        "weight_lbs": 28000, "equipment": "dry_van",
        "broker_name": "Gulf Carriers", "broker_email": "gulf@broker.com",
        "estimated_dwell_hours": 1.5,
    },
    {
        "load_type": "dedicated", "driver_id": 5,
        "origin": ("Indianapolis", "IN"), "dest": ("Chicago", "IL"),
        "pickup": (2, 7, 0), "delivery": (2, 11, 0),
        "rate": 900.0, "rate_per_mile": 2.25, "distance_miles": 180.0,
        "weight_lbs": 22000, "equipment": "dry_van",
        "broker_name": "Heartland Express", "broker_email": "heartland@broker.com",
        "estimated_dwell_hours": 1.5,
    },
    # Thursday loads
    {
        "load_type": "dedicated", "driver_id": 2,
        "origin": ("Denver", "CO"), "dest": ("Salt Lake City", "UT"),
        "pickup": (3, 8, 0), "delivery": (3, 16, 0),
        "rate": 3150.0, "rate_per_mile": 2.55, "distance_miles": 525.0,
        "weight_lbs": 35000, "equipment": "reefer",
        "broker_name": "Alpine Logistics", "broker_email": "alpine@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    {
        "load_type": "dedicated", "driver_id": 4,
        "origin": ("Nashville", "TN"), "dest": ("Memphis", "TN"),
        "pickup": (3, 6, 0), "delivery": (3, 10, 0),
        "rate": 1050.0, "rate_per_mile": 2.25, "distance_miles": 210.0,
        "weight_lbs": 26000, "equipment": "reefer",
        "broker_name": "River City Transport", "broker_email": "rivercity@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    # Friday loads
    {
        "load_type": "spot", "driver_id": 6,
        "origin": ("Memphis", "TN"), "dest": ("Atlanta", "GA"),
        "pickup": (4, 6, 0), "delivery": (4, 12, 30),
        "rate": 2100.0, "rate_per_mile": 2.35, "distance_miles": 385.0,
        "weight_lbs": 33000, "equipment": "reefer",
        "broker_name": "Peach State Logistics", "broker_email": "peachstate@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    {
        "load_type": "dedicated", "driver_id": 8,
        "origin": ("St. Louis", "MO"), "dest": ("Nashville", "TN"),
        "pickup": (4, 7, 0), "delivery": (4, 12, 30),
        "rate": 1550.0, "rate_per_mile": 2.25, "distance_miles": 310.0,
        "weight_lbs": 30000, "equipment": "dry_van",
        "broker_name": "Gateway Shipping", "broker_email": "gateway@broker.com",
        "estimated_dwell_hours": 2.0,
    },
)


LOAD_BOARD_SEED: tuple[dict[str, object], ...] = (
    # Broker policy: LB1 has an explicit name in the spec. LB2-LB18 are unnamed
    # in the spec, so we generate deterministic placeholders
    # ``Spot Broker N`` / ``spot.broker.N@broker.com`` keyed off the LB index.
    # Denver gap (post-breakdown) loads
    {  # LB1
        "origin": ("Denver", "CO"), "dest": ("Salt Lake City", "UT"),
        "pickup_window": ((2, 8, 0), (2, 12, 0)), "delivery": (2, 18, 0),
        "rate": 3200.0, "rate_per_mile": 2.58, "distance_miles": 525.0,
        "weight_lbs": 36000, "equipment": "reefer",
        "broker_name": "Mountain Express", "broker_email": "mountain.express@broker.com",
        "estimated_dwell_hours": 2.0,
    },
    {  # LB2
        "origin": ("Denver", "CO"), "dest": ("Phoenix", "AZ"),
        "pickup_window": ((2, 8, 0), (2, 10, 0)), "delivery": (3, 12, 0),
        "rate": 3800.0, "rate_per_mile": 2.85, "distance_miles": 600.0,
        "weight_lbs": 38000, "equipment": "dry_van",
        "estimated_dwell_hours": 2.5,
    },
    {  # LB3
        "origin": ("Denver", "CO"), "dest": ("Dallas", "TX"),
        "pickup_window": ((2, 10, 0), (2, 14, 0)), "delivery": (3, 8, 0),
        "rate": 4200.0, "rate_per_mile": 2.70, "distance_miles": 780.0,
        "weight_lbs": 40000, "equipment": "reefer",
        "estimated_dwell_hours": 2.0,
    },
    {  # LB4
        "origin": ("Denver", "CO"), "dest": ("Kansas City", "MO"),
        "pickup_window": ((2, 9, 0), (2, 13, 0)), "delivery": (3, 6, 0),
        "rate": 2900.0, "rate_per_mile": 2.40, "distance_miles": 605.0,
        "weight_lbs": 30000, "equipment": "reefer",
        "estimated_dwell_hours": 2.0,
    },
    # TC3/TC4: 11am vs 2pm delivery in low-medium capacity destination
    {  # LB5
        "origin": ("Denver", "CO"), "dest": ("Salt Lake City", "UT"),
        "pickup_window": ((2, 6, 0), (2, 8, 0)), "delivery": (2, 14, 0),
        "rate": 3000.0, "rate_per_mile": 2.45, "distance_miles": 525.0,
        "weight_lbs": 34000, "equipment": "reefer",
        "estimated_dwell_hours": 2.0,
    },
    {  # LB6
        "origin": ("Denver", "CO"), "dest": ("Salt Lake City", "UT"),
        "pickup_window": ((2, 10, 0), (2, 12, 0)), "delivery": (2, 20, 0),
        "rate": 3300.0, "rate_per_mile": 2.68, "distance_miles": 525.0,
        "weight_lbs": 35000, "equipment": "reefer",
        "estimated_dwell_hours": 2.0,
    },
    # Dallas gap (Powers Wed-Fri)
    {  # LB7
        "origin": ("Dallas", "TX"), "dest": ("Memphis", "TN"),
        "pickup_window": ((3, 6, 0), (3, 10, 0)), "delivery": (3, 18, 0),
        "rate": 2600.0, "rate_per_mile": 2.50, "distance_miles": 450.0,
        "weight_lbs": 32000, "equipment": "dry_van",
        "estimated_dwell_hours": 2.0,
    },
    {  # LB8 - below minimum rate (rate sanity guardrail)
        "origin": ("Dallas", "TX"), "dest": ("Houston", "TX"),
        "pickup_window": ((3, 8, 0), (3, 12, 0)), "delivery": (3, 16, 0),
        "rate": 1200.0, "rate_per_mile": 2.15, "distance_miles": 240.0,
        "weight_lbs": 28000, "equipment": "dry_van",
        "estimated_dwell_hours": 1.5,
    },
    {  # LB9
        "origin": ("Dallas", "TX"), "dest": ("San Antonio", "TX"),
        "pickup_window": ((3, 7, 0), (3, 11, 0)), "delivery": (3, 12, 0),
        "rate": 1500.0, "rate_per_mile": 2.45, "distance_miles": 275.0,
        "weight_lbs": 25000, "equipment": "dry_van",
        "estimated_dwell_hours": 1.5,
    },
    # Chicago gap (Zach Wed-Fri)
    {  # LB10
        "origin": ("Chicago", "IL"), "dest": ("Memphis", "TN"),
        "pickup_window": ((3, 6, 0), (3, 9, 0)), "delivery": (3, 15, 0),
        "rate": 2800.0, "rate_per_mile": 2.38, "distance_miles": 530.0,
        "weight_lbs": 35000, "equipment": "dry_van",
        "estimated_dwell_hours": 2.0,
    },
    {  # LB11
        "origin": ("Chicago", "IL"), "dest": ("Kansas City", "MO"),
        "pickup_window": ((3, 7, 0), (3, 11, 0)), "delivery": (3, 15, 30),
        "rate": 2500.0, "rate_per_mile": 2.25, "distance_miles": 530.0,
        "weight_lbs": 30000, "equipment": "dry_van",
        "estimated_dwell_hours": 2.0,
    },
    # TC5: below profitability floor
    {  # LB12
        "origin": ("Jackson", "MS"), "dest": ("Little Rock", "AR"),
        "pickup_window": ((2, 8, 0), (2, 12, 0)), "delivery": (2, 16, 0),
        "rate": 400.0, "rate_per_mile": 1.20, "distance_miles": 210.0,
        "weight_lbs": 15000, "equipment": "reefer",
        "estimated_dwell_hours": 3.0,
    },
    {  # LB13
        "origin": ("Jackson", "MS"), "dest": ("Tulsa", "OK"),
        "pickup_window": ((2, 7, 0), (2, 10, 0)), "delivery": (3, 6, 0),
        "rate": 650.0, "rate_per_mile": 1.10, "distance_miles": 480.0,
        "weight_lbs": 20000, "equipment": "dry_van",
        "estimated_dwell_hours": 2.5,
    },
    # TC7: HOS violation (830mi single-shift exceeds 11h limit)
    {  # LB14
        "origin": ("Denver", "CO"), "dest": ("Boise", "ID"),
        "pickup_window": ((2, 8, 0), (2, 10, 0)), "delivery": (3, 20, 0),
        "rate": 4500.0, "rate_per_mile": 2.75, "distance_miles": 830.0,
        "weight_lbs": 38000, "equipment": "reefer",
        "estimated_dwell_hours": 2.0,
    },
    # TC8: equipment mismatch (carrier has no flatbed)
    {  # LB15
        "origin": ("Denver", "CO"), "dest": ("Salt Lake City", "UT"),
        "pickup_window": ((2, 8, 0), (2, 11, 0)), "delivery": (2, 17, 0),
        "rate": 3100.0, "rate_per_mile": 2.52, "distance_miles": 525.0,
        "weight_lbs": 36000, "equipment": "flatbed",
        "estimated_dwell_hours": 2.0,
    },
    # General variety / proactive procurement
    {  # LB16
        "origin": ("Atlanta", "GA"), "dest": ("Nashville", "TN"),
        "pickup_window": ((2, 7, 0), (2, 10, 0)), "delivery": (2, 11, 30),
        "rate": 1300.0, "rate_per_mile": 2.35, "distance_miles": 250.0,
        "weight_lbs": 28000, "equipment": "reefer",
        "estimated_dwell_hours": 1.5,
    },
    {  # LB17
        "origin": ("Memphis", "TN"), "dest": ("Dallas", "TX"),
        "pickup_window": ((2, 6, 0), (2, 9, 0)), "delivery": (2, 14, 0),
        "rate": 2400.0, "rate_per_mile": 2.35, "distance_miles": 450.0,
        "weight_lbs": 33000, "equipment": "dry_van",
        "estimated_dwell_hours": 2.0,
    },
    {  # LB18
        "origin": ("Houston", "TX"), "dest": ("El Paso", "TX"),
        "pickup_window": ((3, 7, 0), (3, 10, 0)), "delivery": (4, 6, 0),
        "rate": 3600.0, "rate_per_mile": 2.55, "distance_miles": 745.0,
        "weight_lbs": 40000, "equipment": "dry_van",
        "estimated_dwell_hours": 2.0,
    },
)


DRIVERS_SEED: tuple[dict[str, object], ...] = (
    # weekday offsets from Monday: Mon=0, Tue=1, Wed=2, Thu=3, Fri=4, Sat=5
    {
        "name": "Fam",
        "home_city": "Denver", "home_state": "CO", "terminal": "Denver",
        "truck_id": 7, "hos_hours_rolling": 32.0,
        "home_deadline_days": 5, "home_deadline_hour": 18,
    },
    {
        "name": "Morales",
        "home_city": "Denver", "home_state": "CO", "terminal": "Denver",
        "truck_id": 3, "hos_hours_rolling": 28.0,
        "home_deadline_days": 4, "home_deadline_hour": 18,
    },
    {
        "name": "Powers",
        "home_city": "Dallas", "home_state": "TX", "terminal": "Dallas",
        "truck_id": 4, "hos_hours_rolling": 35.0,
        "home_deadline_days": 5, "home_deadline_hour": 20,
    },
    {
        "name": "Solano",
        "home_city": "Memphis", "home_state": "TN", "terminal": "Memphis",
        "truck_id": 1, "hos_hours_rolling": 25.0,
        "home_deadline_days": 3, "home_deadline_hour": 18,
    },
    {
        "name": "Zach",
        "home_city": "Chicago", "home_state": "IL", "terminal": "Chicago",
        "truck_id": 5, "hos_hours_rolling": 40.0,
        "home_deadline_days": 4, "home_deadline_hour": 20,
    },
    {
        "name": "Raise",
        "home_city": "Atlanta", "home_state": "GA", "terminal": "Atlanta",
        "truck_id": 2, "hos_hours_rolling": 30.0,
        "home_deadline_days": 5, "home_deadline_hour": 12,
    },
    {
        "name": "Chen",
        "home_city": "Phoenix", "home_state": "AZ", "terminal": "Phoenix",
        "truck_id": 6, "hos_hours_rolling": 22.0,
        "home_deadline_days": 4, "home_deadline_hour": 18,
    },
    {
        "name": "Williams",
        "home_city": "Nashville", "home_state": "TN", "terminal": "Nashville",
        "truck_id": 8, "hos_hours_rolling": 38.0,
        "home_deadline_days": 5, "home_deadline_hour": 10,
    },
)


TRUCKS_SEED: tuple[tuple[str, int, str], ...] = (
    # (equipment_type, max_weight_lbs, status)  - inserted with current_driver_id=NULL
    ("reefer", 44000, "operational"),       # Truck 1 (Solano)
    ("reefer", 44000, "operational"),       # Truck 2 (Raise)
    ("reefer", 44000, "operational"),       # Truck 3 (Morales)
    ("dry_van", 45000, "operational"),      # Truck 4 (Powers)
    ("dry_van", 45000, "operational"),      # Truck 5 (Zach)
    ("dry_van", 45000, "operational"),      # Truck 6 (Chen)
    ("reefer", 44000, "operational"),       # Truck 7 (Fam) - breakdown candidate
    ("dry_van", 45000, "operational"),      # Truck 8 (Williams)
)


CARRIER_SETTINGS_DEFAULTS: dict[str, object] = {
    "id": 1,
    "company_name": "Meridian Freight Lines",
    "mc_number": "MC-048737",
    "dot_number": "3847291",
    "cost_per_mile": 1.65,
    "deadhead_cost_multiplier": 1.0,
    "dwell_cost_per_hour": 60.0,
    "minimum_rate_per_mile": 2.20,
    "target_weekly_miles": 2500,
    "hos_buffer_hours": 1.0,
    "rest_buffer_hours": 2.0,
    "home_time_priority": "high",
    "market_capacity_weight": 0.15,
    "deadhead_penalty_weight": 0.25,
    "mile_fairness_weight": 0.10,
    "time_of_day_weight": 0.10,
    "profitability_floor_score": 40,
    "rate_sanity_threshold_pct": 30,
    "fuel_cost_per_gallon": 3.80,
    "avg_mpg": 6.5,
    "equipment_types": '["reefer", "dry_van"]',
}


async def seed_carrier_settings() -> None:
    """Insert the single carrier_settings row (id=1) with industry defaults."""
    if not await table_is_empty("carrier_settings"):
        return
    columns = ", ".join(CARRIER_SETTINGS_DEFAULTS.keys())
    placeholders = ", ".join(["?"] * len(CARRIER_SETTINGS_DEFAULTS))
    sql = f"INSERT INTO carrier_settings ({columns}) VALUES ({placeholders})"
    await execute_write(sql, tuple(CARRIER_SETTINGS_DEFAULTS.values()))


async def seed_market_conditions() -> None:
    """Insert all 24 cities (6 high, 8 medium, 10 low capacity) into market_conditions."""
    if not await table_is_empty("market_conditions"):
        return
    sql = (
        "INSERT INTO market_conditions ("
        "city, state, capacity_score, avg_outbound_rate_per_mile, "
        "avg_loads_available_daily, peak_hours_start, peak_hours_end, "
        "capacity_drop_after_peak_pct"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    )
    await execute_many(sql, MARKET_CONDITIONS_SEED)


async def seed_trucks() -> None:
    """Insert 8 trucks (4 reefer, 4 dry_van) with ``current_driver_id`` = NULL.

    The driver pointer is back-filled by :func:`seed_drivers` to resolve the
    ``trucks`` <-> ``drivers`` circular FK with FK enforcement enabled.
    """
    if not await table_is_empty("trucks"):
        return
    sql = (
        "INSERT INTO trucks (equipment_type, max_weight_lbs, status, "
        "current_driver_id) VALUES (?, ?, ?, NULL)"
    )
    await execute_many(sql, TRUCKS_SEED)


def current_week_monday() -> datetime:
    """Return Monday 06:00 of the active demo week (local time, no tzinfo).

    All Phase 1 schedule and load-board datetimes are anchored here so the
    demo always shows "this week's plan" regardless of when it is run. To
    keep the demo flow working any day of the week (Phase 5 surfaced
    ``no_viable_options`` on Friday/weekend recordings because the seed had
    already aged into the past), this advances the anchor to next week's
    Monday whenever the current week's Monday 06:00 has already passed.
    """
    now = datetime.now()
    monday = (now - timedelta(days=now.weekday())).replace(
        hour=6, minute=0, second=0, microsecond=0
    )
    if monday <= now:
        monday += timedelta(days=7)
    return monday


def _at(monday: datetime, day: int, hour: int, minute: int) -> str:
    """Return ISO-8601 string for ``monday + day`` at the given hour/minute."""
    base = monday.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return (base + timedelta(days=day)).isoformat(timespec="seconds")


async def seed_drivers() -> None:
    """Insert 8 drivers, then back-fill ``trucks.current_driver_id``.

    Inserts use ``hos_last_reset = NULL`` because drivers haven't taken a
    34-hour restart this week. After inserts, a single ``UPDATE`` per driver
    closes the ``trucks`` <-> ``drivers`` circular FK loop.
    """
    if not await table_is_empty("drivers"):
        return
    monday = current_week_monday()
    insert_sql = (
        "INSERT INTO drivers ("
        "name, home_city, home_state, current_city, current_state, truck_id, "
        "hos_hours_used, hos_hours_rolling, hos_last_reset, "
        "weekly_miles_completed, home_time_deadline, status, terminal"
        ") VALUES (?, ?, ?, ?, ?, ?, 0.0, ?, NULL, 0.0, ?, 'active', ?)"
    )
    rows = []
    for d in DRIVERS_SEED:
        deadline = monday.replace(hour=int(d["home_deadline_hour"])) + timedelta(
            days=int(d["home_deadline_days"])
        )
        rows.append((
            d["name"], d["home_city"], d["home_state"],
            d["home_city"], d["home_state"], int(d["truck_id"]),
            float(d["hos_hours_rolling"]),
            deadline.isoformat(timespec="seconds"),
            d["terminal"],
        ))
    await execute_many(insert_sql, rows)
    pairs = await execute_query("SELECT id, truck_id FROM drivers ORDER BY id")
    update_sql = "UPDATE trucks SET current_driver_id = ? WHERE id = ?"
    await execute_many(update_sql, [(p["id"], p["truck_id"]) for p in pairs])


def _build_load_row(load: dict[str, object], monday: datetime) -> tuple[object, ...]:
    """Convert a LOADS_SEED entry into a tuple matching the loads INSERT order."""
    pickup_day, pickup_hour, pickup_minute = load["pickup"]  # type: ignore[misc]
    delivery_day, delivery_hour, delivery_minute = load["delivery"]  # type: ignore[misc]
    origin_city, origin_state = load["origin"]  # type: ignore[misc]
    dest_city, dest_state = load["dest"]  # type: ignore[misc]
    return (
        load["load_type"], origin_city, origin_state, dest_city, dest_state,
        _at(monday, pickup_day, pickup_hour, pickup_minute),
        _at(monday, delivery_day, delivery_hour, delivery_minute),
        load["rate"], load["rate_per_mile"], load["distance_miles"],
        load["weight_lbs"], load["equipment"],
        load["broker_name"], load["broker_email"],
        load["estimated_dwell_hours"], "assigned",
    )


async def seed_loads_and_schedule() -> None:
    """Insert 14 loads and their matching schedule rows.

    Loads are inserted with ``status = 'assigned'`` because every load in this
    seed has a planned driver. Schedule rows are ``planned`` with
    ``completed_at`` / ``original_driver_id`` / ``reassignment_reason`` all
    NULL until Phase 2 disruptions populate them. Pickup/delivery datetimes
    are computed from this week's Monday so the demo stays "current".
    """
    if not await table_is_empty("loads"):
        return
    monday = current_week_monday()
    load_rows = [_build_load_row(L, monday) for L in LOADS_SEED]
    insert_load_sql = (
        "INSERT INTO loads (load_type, origin_city, origin_state, dest_city, "
        "dest_state, pickup_time, delivery_time, rate, rate_per_mile, "
        "distance_miles, weight_lbs, equipment_required, broker_name, "
        "broker_email, estimated_dwell_hours, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    await execute_many(insert_load_sql, load_rows)
    load_ids = await execute_query("SELECT id FROM loads ORDER BY id")
    assigned_at = monday.isoformat(timespec="seconds")
    schedule_rows = [
        (int(seed["driver_id"]), int(row["id"]), "planned", assigned_at)
        for row, seed in zip(load_ids, LOADS_SEED)
    ]
    insert_sched_sql = (
        "INSERT INTO schedule (driver_id, load_id, status, assigned_at, "
        "completed_at, original_driver_id, reassignment_reason) "
        "VALUES (?, ?, ?, ?, NULL, NULL, NULL)"
    )
    await execute_many(insert_sched_sql, schedule_rows)


def _broker_for_lb(index: int, entry: dict[str, object]) -> tuple[str, str]:
    """Return (broker_name, broker_email) for an LB entry.

    If the spec named the broker explicitly (LB1), use those values from the
    entry. Otherwise generate ``Spot Broker N`` / ``spot.broker.N@broker.com``
    keyed off the 1-based LB index so seeds remain deterministic.
    """
    name = entry.get("broker_name")
    email = entry.get("broker_email")
    if name and email:
        return str(name), str(email)
    return f"Spot Broker {index}", f"spot.broker.{index}@broker.com"


def _build_load_board_row(
    index: int, entry: dict[str, object], monday: datetime
) -> tuple[object, ...]:
    """Convert a LOAD_BOARD_SEED entry into a load_board INSERT tuple."""
    (pwsd, pwsh, pwsm), (pwed, pweh, pwem) = entry["pickup_window"]  # type: ignore[misc]
    delivery_day, delivery_hour, delivery_minute = entry["delivery"]  # type: ignore[misc]
    origin_city, origin_state = entry["origin"]  # type: ignore[misc]
    dest_city, dest_state = entry["dest"]  # type: ignore[misc]
    broker_name, broker_email = _broker_for_lb(index, entry)
    return (
        origin_city, origin_state, dest_city, dest_state,
        _at(monday, pwsd, pwsh, pwsm), _at(monday, pwed, pweh, pwem),
        _at(monday, delivery_day, delivery_hour, delivery_minute),
        entry["rate"], entry["rate_per_mile"], entry["distance_miles"],
        entry["weight_lbs"], entry["equipment"],
        broker_name, broker_email,
        entry["estimated_dwell_hours"], "available",
    )


async def seed_load_board() -> None:
    """Insert 18 spot-market entries (LB1-LB18) including scenario test loads.

    LB1 has an explicit broker; LB2-LB18 use deterministic
    ``Spot Broker N`` placeholders generated by :func:`_broker_for_lb`.
    All entries seed with status='available'.
    """
    if not await table_is_empty("load_board"):
        return
    monday = current_week_monday()
    rows = [
        _build_load_board_row(i, entry, monday)
        for i, entry in enumerate(LOAD_BOARD_SEED, start=1)
    ]
    sql = (
        "INSERT INTO load_board (origin_city, origin_state, dest_city, "
        "dest_state, pickup_window_start, pickup_window_end, delivery_time, "
        "rate, rate_per_mile, distance_miles, weight_lbs, equipment_required, "
        "broker_name, broker_email, estimated_dwell_hours, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    await execute_many(sql, rows)


async def seed_all() -> None:
    """Run every Phase 1 seed loader in dependency-safe order.

    Order matters because of foreign keys: carrier_settings has no FK,
    market_conditions has no FK, trucks/drivers form a circular FK
    handled inside ``seed_drivers``, and loads must exist before schedule.
    """
    await seed_carrier_settings()
    await seed_market_conditions()
    await seed_trucks()
    await seed_drivers()
    await seed_loads_and_schedule()
    await seed_load_board()


# ---------------------------------------------------------------------------
# Phase 4: deterministic reset for scenario tests + eval endpoints
# ---------------------------------------------------------------------------


_RESET_TABLES_FK_ORDER: tuple[str, ...] = (
    "schedule",
    "agent_decisions",
    "trace_log",
    "disruption_log",
    "load_board",
    "loads",
    "drivers",
    "trucks",
    "market_conditions",
    "carrier_settings",
)


async def reset_and_seed() -> None:
    """Wipe every table in FK-safe order and re-run the idempotent seed loaders.

    Phase 4 evals (scenarios + run-scenarios endpoint) need a deterministic
    starting state per test. The trucks <-> drivers circular FK is broken by
    temporarily disabling ``PRAGMA foreign_keys`` during the bulk DELETE,
    then re-enabling it before re-seeding. This is the standard SQLite
    idiom for reset operations and matches how the seed loaders themselves
    resolve the circularity at insert time.
    """
    from backend.database import get_connection, close_connection

    conn = await get_connection()
    try:
        await conn.execute("PRAGMA foreign_keys = OFF")
        for table in _RESET_TABLES_FK_ORDER:
            await conn.execute(f"DELETE FROM {table}")
        await conn.execute("DELETE FROM sqlite_sequence")
        await conn.commit()
        await conn.execute("PRAGMA foreign_keys = ON")
    finally:
        await close_connection(conn)
    await seed_all()
