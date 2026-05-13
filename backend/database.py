"""SQLite access via aiosqlite: connection helpers and schema initialization.

Every helper opens a short-lived connection so each FastAPI request gets its
own isolated transaction. PRAGMA foreign_keys must be set per-connection in
SQLite, so it is enabled inside ``get_connection``.

The schema covers all 10 tables described in PROJECT.md "Data Model (SQLite)".
Tables required only in later phases (``disruption_log``, ``agent_decisions``,
``trace_log``) are created here but remain unseeded until Phase 2/3 runtime
events populate them.

The ``trucks`` <-> ``drivers`` foreign keys are circular: ``drivers.truck_id``
references ``trucks.id`` (NOT NULL) and ``trucks.current_driver_id`` references
``drivers.id`` (nullable). SQLite allows declaring a FK to a yet-uncreated
table, so the order of CREATE TABLE statements is not load-bearing; circularity
is resolved at seed time by inserting trucks with ``current_driver_id = NULL``
first, then back-filling once drivers exist.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

import aiosqlite

from backend.config import DATABASE_PATH


SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS trucks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        equipment_type TEXT NOT NULL,
        max_weight_lbs INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'operational',
        current_driver_id INTEGER,
        FOREIGN KEY (current_driver_id) REFERENCES drivers(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS drivers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        home_city TEXT NOT NULL,
        home_state TEXT NOT NULL,
        current_city TEXT NOT NULL,
        current_state TEXT NOT NULL,
        truck_id INTEGER NOT NULL,
        hos_hours_used REAL NOT NULL DEFAULT 0,
        hos_hours_rolling REAL NOT NULL DEFAULT 0,
        hos_last_reset TEXT,
        weekly_miles_completed REAL NOT NULL DEFAULT 0,
        home_time_deadline TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        terminal TEXT NOT NULL,
        FOREIGN KEY (truck_id) REFERENCES trucks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS loads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        load_type TEXT NOT NULL,
        origin_city TEXT NOT NULL,
        origin_state TEXT NOT NULL,
        dest_city TEXT NOT NULL,
        dest_state TEXT NOT NULL,
        pickup_time TEXT NOT NULL,
        delivery_time TEXT NOT NULL,
        rate REAL NOT NULL,
        rate_per_mile REAL NOT NULL,
        distance_miles REAL NOT NULL,
        weight_lbs INTEGER NOT NULL,
        equipment_required TEXT NOT NULL,
        broker_name TEXT NOT NULL,
        broker_email TEXT NOT NULL,
        estimated_dwell_hours REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'unassigned'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schedule (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        driver_id INTEGER NOT NULL,
        load_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'planned',
        assigned_at TEXT NOT NULL,
        completed_at TEXT,
        original_driver_id INTEGER,
        reassignment_reason TEXT,
        FOREIGN KEY (driver_id) REFERENCES drivers(id),
        FOREIGN KEY (load_id) REFERENCES loads(id),
        FOREIGN KEY (original_driver_id) REFERENCES drivers(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS load_board (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        origin_city TEXT NOT NULL,
        origin_state TEXT NOT NULL,
        dest_city TEXT NOT NULL,
        dest_state TEXT NOT NULL,
        pickup_window_start TEXT NOT NULL,
        pickup_window_end TEXT NOT NULL,
        delivery_time TEXT NOT NULL,
        rate REAL NOT NULL,
        rate_per_mile REAL NOT NULL,
        distance_miles REAL NOT NULL,
        weight_lbs INTEGER NOT NULL,
        equipment_required TEXT NOT NULL,
        broker_name TEXT NOT NULL,
        broker_email TEXT NOT NULL,
        estimated_dwell_hours REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'available'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS market_conditions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        city TEXT NOT NULL,
        state TEXT NOT NULL,
        capacity_score INTEGER NOT NULL,
        avg_outbound_rate_per_mile REAL NOT NULL,
        avg_loads_available_daily INTEGER NOT NULL,
        peak_hours_start TEXT NOT NULL,
        peak_hours_end TEXT NOT NULL,
        capacity_drop_after_peak_pct INTEGER NOT NULL,
        UNIQUE (city, state)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS carrier_settings (
        id INTEGER PRIMARY KEY,
        company_name TEXT NOT NULL,
        mc_number TEXT NOT NULL,
        dot_number TEXT NOT NULL,
        cost_per_mile REAL NOT NULL DEFAULT 1.65,
        deadhead_cost_multiplier REAL NOT NULL DEFAULT 1.0,
        dwell_cost_per_hour REAL NOT NULL DEFAULT 60.0,
        minimum_rate_per_mile REAL NOT NULL DEFAULT 2.20,
        target_weekly_miles INTEGER NOT NULL DEFAULT 2500,
        hos_buffer_hours REAL NOT NULL DEFAULT 1.0,
        rest_buffer_hours REAL NOT NULL DEFAULT 2.0,
        home_time_priority TEXT NOT NULL DEFAULT 'high',
        market_capacity_weight REAL NOT NULL DEFAULT 0.15,
        deadhead_penalty_weight REAL NOT NULL DEFAULT 0.25,
        mile_fairness_weight REAL NOT NULL DEFAULT 0.10,
        time_of_day_weight REAL NOT NULL DEFAULT 0.10,
        profitability_floor_score INTEGER NOT NULL DEFAULT 40,
        rate_sanity_threshold_pct INTEGER NOT NULL DEFAULT 30,
        fuel_cost_per_gallon REAL NOT NULL DEFAULT 3.80,
        avg_mpg REAL NOT NULL DEFAULT 6.5,
        equipment_types TEXT NOT NULL DEFAULT '["reefer", "dry_van"]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS disruption_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        driver_id INTEGER NOT NULL,
        disruption_type TEXT NOT NULL,
        description TEXT NOT NULL,
        context TEXT NOT NULL,
        triggered_at TEXT NOT NULL,
        resolved_at TEXT,
        reassignments_json TEXT NOT NULL DEFAULT '[]',
        cascade_count INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY (driver_id) REFERENCES drivers(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        disruption_id INTEGER NOT NULL,
        agent_name TEXT NOT NULL,
        input_summary TEXT NOT NULL,
        output_summary TEXT NOT NULL,
        recommended_load_id INTEGER,
        cycle_profit_score REAL,
        quality_grade TEXT NOT NULL DEFAULT 'C',
        dispatcher_action TEXT NOT NULL DEFAULT 'pending',
        override_load_id INTEGER,
        override_reason TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (disruption_id) REFERENCES disruption_log(id),
        FOREIGN KEY (recommended_load_id) REFERENCES load_board(id),
        FOREIGN KEY (override_load_id) REFERENCES load_board(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trace_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        disruption_id INTEGER,
        timestamp TEXT NOT NULL,
        component TEXT NOT NULL,
        event_type TEXT NOT NULL,
        message TEXT NOT NULL,
        details_json TEXT,
        duration_ms INTEGER,
        FOREIGN KEY (disruption_id) REFERENCES disruption_log(id)
    )
    """,
)


async def get_connection() -> aiosqlite.Connection:
    """Open a fresh aiosqlite connection with row-dict access and FKs enforced."""
    conn = await aiosqlite.connect(DATABASE_PATH)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys = ON")
    return conn


async def close_connection(conn: aiosqlite.Connection) -> None:
    """Close the given aiosqlite connection."""
    await conn.close()


async def execute_query(
    sql: str, params: Sequence[Any] | None = None
) -> list[aiosqlite.Row]:
    """Run a SELECT and return all rows.

    Returns aiosqlite.Row objects supporting both index and key access.
    """
    conn = await get_connection()
    try:
        cursor = await conn.execute(sql, params or ())
        rows = await cursor.fetchall()
        await cursor.close()
        return list(rows)
    finally:
        await close_connection(conn)


async def execute_query_one(
    sql: str, params: Sequence[Any] | None = None
) -> aiosqlite.Row | None:
    """Run a SELECT and return the first row (or None)."""
    conn = await get_connection()
    try:
        cursor = await conn.execute(sql, params or ())
        row = await cursor.fetchone()
        await cursor.close()
        return row
    finally:
        await close_connection(conn)


async def execute_write(
    sql: str, params: Sequence[Any] | None = None
) -> int:
    """Run an INSERT/UPDATE/DELETE and return ``lastrowid`` for inserts.

    For UPDATE/DELETE the lastrowid is irrelevant; callers ignore it.
    """
    conn = await get_connection()
    try:
        cursor = await conn.execute(sql, params or ())
        await conn.commit()
        last_id = cursor.lastrowid or 0
        await cursor.close()
        return last_id
    finally:
        await close_connection(conn)


async def execute_many(
    sql: str, param_seq: Iterable[Sequence[Any]]
) -> None:
    """Run an executemany write against a single connection inside one commit."""
    conn = await get_connection()
    try:
        await conn.executemany(sql, list(param_seq))
        await conn.commit()
    finally:
        await close_connection(conn)


async def _migrate_disruption_log(conn: aiosqlite.Connection) -> None:
    """Add ``dispatch_state_json`` column to ``disruption_log`` if missing.

    Phase 3 persists the full ``DispatchState`` (engine + agent fields + trace +
    rejected_load_ids) so the supervisor can resume from approve/reject/override
    endpoints. Idempotent: re-runs are safe because we check ``PRAGMA table_info``
    before issuing ``ALTER TABLE``.
    """
    cursor = await conn.execute("PRAGMA table_info(disruption_log)")
    rows = await cursor.fetchall()
    await cursor.close()
    columns = {row[1] for row in rows}
    if "dispatch_state_json" not in columns:
        await conn.execute(
            "ALTER TABLE disruption_log ADD COLUMN dispatch_state_json TEXT"
        )


async def init_db() -> None:
    """Create all 10 tables if they don't exist; safe to run on every startup.

    Also runs Phase 3's ``dispatch_state_json`` migration on
    ``disruption_log`` so the supervisor's HITL persistence works on
    pre-existing databases.
    """
    conn = await get_connection()
    try:
        for ddl in SCHEMA_STATEMENTS:
            await conn.execute(ddl)
        await _migrate_disruption_log(conn)
        await conn.commit()
    finally:
        await close_connection(conn)


async def table_is_empty(table_name: str) -> bool:
    """Return True iff ``table_name`` has zero rows. Used by seed idempotency."""
    conn = await get_connection()
    try:
        cursor = await conn.execute(f"SELECT COUNT(*) AS c FROM {table_name}")
        row = await cursor.fetchone()
        await cursor.close()
        return (row[0] if row else 0) == 0
    finally:
        await close_connection(conn)
