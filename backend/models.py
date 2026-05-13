"""Pydantic schemas and shared enums for Phase 1 API endpoints.

Every response model corresponds to a row of one of the 10 SQLite tables
(plus a few composed views like ``WeeklyScheduleResponse``). Enums constrain
status / category fields to the same values the cursorrules and PROJECT.md
schema declare; they double as runtime validators on incoming data.

Generic ``SuccessSingle`` / ``SuccessList`` wrappers exist because the
.cursorrules API contract requires every successful response to be of the form
``{"data": ...}`` (or ``{"data": [...], "pagination": {...}}`` for collections).
The ``/health`` endpoint is documented as the single exception and returns its
own flat ``HealthResponse``.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field


T = TypeVar("T")


class DriverStatus(str, Enum):
    """Per-driver lifecycle status; PROJECT.md drivers.status."""

    ACTIVE = "active"
    SICK = "sick"
    OFF_DUTY = "off_duty"


class TruckStatus(str, Enum):
    """Per-truck operational status; PROJECT.md trucks.status."""

    OPERATIONAL = "operational"
    BREAKDOWN = "breakdown"
    MAINTENANCE = "maintenance"


class LoadStatus(str, Enum):
    """Lifecycle of a scheduled load; PROJECT.md loads.status."""

    ASSIGNED = "assigned"
    UNASSIGNED = "unassigned"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class ScheduleStatus(str, Enum):
    """Status of a schedule row (driver+load assignment)."""

    PLANNED = "planned"
    ACTIVE = "active"
    DISRUPTED = "disrupted"
    REASSIGNED = "reassigned"
    COMPLETED = "completed"


class LoadBoardStatus(str, Enum):
    """Spot-market entry availability."""

    AVAILABLE = "available"
    BOOKED = "booked"
    EXPIRED = "expired"


class EquipmentType(str, Enum):
    """Trailer / equipment categories used by trucks and loads."""

    REEFER = "reefer"
    DRY_VAN = "dry_van"
    FLATBED = "flatbed"


class LoadType(str, Enum):
    """Whether a load is a recurring dedicated lane or a one-off spot job."""

    DEDICATED = "dedicated"
    SPOT = "spot"


class HomeTimePriority(str, Enum):
    """Carrier policy on home time vs revenue tradeoff."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class DisruptionType(str, Enum):
    """Types of disruptions the engine + agents can react to (Phase 2/3)."""

    TRUCK_BREAKDOWN = "truck_breakdown"
    DRIVER_SICK = "driver_sick"
    HOME_TIME_CHANGE = "home_time_change"
    PICKUP_RESCHEDULE = "pickup_reschedule"


class AgentName(str, Enum):
    """The five specialist agents orchestrated by the supervisor (Phase 3)."""

    REPLANNING = "replanning"
    LOAD_SCOUT = "load_scout"
    MARKET_INTEL = "market_intel"
    BROKER_OUTREACH = "broker_outreach"
    SCHEDULE_MONITOR = "schedule_monitor"


class TraceComponent(str, Enum):
    """Where a trace event originated (engine, supervisor, agent, guardrail)."""

    ENGINE = "engine"
    SUPERVISOR = "supervisor"
    REPLANNING = "replanning"
    LOAD_SCOUT = "load_scout"
    MARKET_INTEL = "market_intel"
    BROKER_OUTREACH = "broker_outreach"
    SCHEDULE_MONITOR = "schedule_monitor"
    GUARDRAIL = "guardrail"


class TraceEventType(str, Enum):
    """Lifecycle event type for a trace_log row."""

    STARTED = "started"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    WARNING = "warning"
    ERROR = "error"
    DECISION = "decision"
    APPROVAL = "approval"


class DispatcherAction(str, Enum):
    """Dispatcher response to an agent recommendation (Phase 3 RLHF foundation)."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    OVERRIDE = "override"


class QualityGrade(str, Enum):
    """Decision-quality letter grade assigned by Phase 4 evals."""

    A = "A"
    B = "B"
    C = "C"
    D = "D"
    F = "F"


class DriverResponse(BaseModel):
    """Driver row returned by the API; mirrors the drivers SQLite table."""

    id: int
    name: str
    home_city: str
    home_state: str
    current_city: str
    current_state: str
    truck_id: int
    hos_hours_used: float
    hos_hours_rolling: float
    hos_last_reset: datetime | None = None
    weekly_miles_completed: float
    home_time_deadline: datetime
    status: DriverStatus
    terminal: str


class TruckResponse(BaseModel):
    """Truck row returned by the API; mirrors the trucks SQLite table."""

    id: int
    equipment_type: EquipmentType
    max_weight_lbs: int
    status: TruckStatus
    current_driver_id: int | None = None


class LoadResponse(BaseModel):
    """Scheduled load row returned by the API."""

    id: int
    load_type: LoadType
    origin_city: str
    origin_state: str
    dest_city: str
    dest_state: str
    pickup_time: datetime
    delivery_time: datetime
    rate: float
    rate_per_mile: float
    distance_miles: float
    weight_lbs: int
    equipment_required: EquipmentType
    broker_name: str
    broker_email: str
    estimated_dwell_hours: float
    status: LoadStatus


class ScheduleSlot(BaseModel):
    """Schedule entry shown inside a driver-grouped weekly view (no driver field)."""

    id: int
    status: ScheduleStatus
    assigned_at: datetime
    completed_at: datetime | None = None
    original_driver_id: int | None = None
    reassignment_reason: str | None = None
    load: LoadResponse


class ScheduleResponse(ScheduleSlot):
    """Standalone schedule entry with the driver embedded."""

    driver: DriverResponse


class LoadBoardResponse(BaseModel):
    """Spot-market load_board row returned by the API."""

    id: int
    origin_city: str
    origin_state: str
    dest_city: str
    dest_state: str
    pickup_window_start: datetime
    pickup_window_end: datetime
    delivery_time: datetime
    rate: float
    rate_per_mile: float
    distance_miles: float
    weight_lbs: int
    equipment_required: EquipmentType
    broker_name: str
    broker_email: str
    estimated_dwell_hours: float
    status: LoadBoardStatus


class MarketConditionResponse(BaseModel):
    """Market conditions for a single city."""

    id: int
    city: str
    state: str
    capacity_score: int = Field(ge=1, le=10)
    avg_outbound_rate_per_mile: float
    avg_loads_available_daily: int
    peak_hours_start: str
    peak_hours_end: str
    capacity_drop_after_peak_pct: int


class CarrierSettingsResponse(BaseModel):
    """Single-row carrier_settings (id always 1 in this demo)."""

    id: int
    company_name: str
    mc_number: str
    dot_number: str
    cost_per_mile: float
    deadhead_cost_multiplier: float
    dwell_cost_per_hour: float
    minimum_rate_per_mile: float
    target_weekly_miles: int
    hos_buffer_hours: float
    rest_buffer_hours: float
    home_time_priority: HomeTimePriority
    market_capacity_weight: float
    deadhead_penalty_weight: float
    mile_fairness_weight: float
    time_of_day_weight: float
    profitability_floor_score: int
    rate_sanity_threshold_pct: int
    fuel_cost_per_gallon: float
    avg_mpg: float
    equipment_types: str


class CarrierSettingsUpdate(BaseModel):
    """Partial-update payload for PATCH /api/v1/carrier-settings.

    Every field is optional. ``model_config(extra="forbid")`` rejects unknown
    keys so typos fail loudly instead of being silently ignored.
    """

    model_config = ConfigDict(extra="forbid")

    company_name: str | None = None
    mc_number: str | None = None
    dot_number: str | None = None
    cost_per_mile: float | None = None
    deadhead_cost_multiplier: float | None = None
    dwell_cost_per_hour: float | None = None
    minimum_rate_per_mile: float | None = None
    target_weekly_miles: int | None = None
    hos_buffer_hours: float | None = None
    rest_buffer_hours: float | None = None
    home_time_priority: HomeTimePriority | None = None
    market_capacity_weight: float | None = None
    deadhead_penalty_weight: float | None = None
    mile_fairness_weight: float | None = None
    time_of_day_weight: float | None = None
    profitability_floor_score: int | None = None
    rate_sanity_threshold_pct: int | None = None
    fuel_cost_per_gallon: float | None = None
    avg_mpg: float | None = None
    equipment_types: str | None = None


class DisruptionRequest(BaseModel):
    """Body for POST /api/v1/disruptions (Phase 2 will implement)."""

    driver_id: int
    disruption_type: DisruptionType
    context: dict[str, Any] | None = None


class DisruptionResponse(BaseModel):
    """disruption_log row returned by the API."""

    id: int
    driver_id: int
    disruption_type: DisruptionType
    description: str
    context: str
    triggered_at: datetime
    resolved_at: datetime | None = None
    reassignments_json: str
    cascade_count: int


class TraceLogResponse(BaseModel):
    """trace_log row returned by the API."""

    id: int
    disruption_id: int | None = None
    timestamp: datetime
    component: TraceComponent
    event_type: TraceEventType
    message: str
    details_json: str | None = None
    duration_ms: int | None = None


class AgentDecisionResponse(BaseModel):
    """agent_decisions row returned by the API.

    ``quality_grade`` is a free-form string here (not the :class:`QualityGrade`
    enum) so Phase 3's sentinel ``'pending'`` value parses cleanly.
    Phase 4's grader UPDATEs these rows to real A/B/C/D/F letters; consumers
    that care about graded values can validate against
    :class:`QualityGrade` themselves.
    """

    id: int
    disruption_id: int
    agent_name: AgentName
    input_summary: str
    output_summary: str
    recommended_load_id: int | None = None
    cycle_profit_score: float | None = None
    quality_grade: str
    dispatcher_action: DispatcherAction
    override_load_id: int | None = None
    override_reason: str | None = None
    created_at: datetime


class AgentDecisionRowResponse(BaseModel):
    """Flattened agent_decisions row joined with disruption_log for the UI's
    Recent Decisions table.

    The Phase 4 grader writes a row per agent per disruption; the Evaluations
    tab needs the disruption type and timestamp alongside the grade so the
    operator can scan recent activity in chronological order without an N+1
    fetch over ``/decisions/{id}/state``.
    """

    id: int
    disruption_id: int
    disruption_type: DisruptionType
    agent_name: AgentName
    recommended_load_id: int | None = None
    override_load_id: int | None = None
    quality_grade: str
    dispatcher_action: DispatcherAction
    created_at: datetime


class WeeklyDriverEntry(BaseModel):
    """One driver and their assigned loads in chronological order."""

    driver: DriverResponse
    schedule: list[ScheduleSlot]


class WeeklyScheduleResponse(BaseModel):
    """Dashboard view: every driver grouped with their week's loads."""

    drivers: list[WeeklyDriverEntry]


class DriveTimeResponse(BaseModel):
    """Drive-time matrix lookup result for a single (origin, destination) pair."""

    origin_city: str
    origin_state: str
    dest_city: str
    dest_state: str
    hours: float
    miles: int


class HealthResponse(BaseModel):
    """Flat shape for the /health endpoint (documented exception to data-wrap)."""

    status: str
    database: str
    tables: int


class ConstraintCheckResult(BaseModel):
    """One hard-constraint outcome with explanation, suitable for direct UI use."""

    passed: bool
    constraint_name: str
    explanation: str


class ScoringBreakdown(BaseModel):
    """Full transparent breakdown of a single cycle profit score.

    Fuel cost is reported for visibility but is NOT subtracted from
    ``net_profit`` (``cost_per_mile`` already represents operating
    cost; double counting would distort the profit signal).
    """

    revenue: float
    deadhead_cost: float
    loaded_cost: float
    dwell_cost: float
    fuel_cost: float
    net_profit: float
    deadhead_miles: float
    deadhead_hours: float
    sub_scores: dict[str, float]
    weights: dict[str, float]
    weighted_score: float
    profit_percentile: float
    final_score: float


class ScoreLoadResponse(BaseModel):
    """Wrapper for /optimizer/score-load so the response is self-describing."""

    driver_id: int
    load_board_id: int
    scoring: ScoringBreakdown


class ReassignmentEntry(BaseModel):
    """A single load that moved from one driver to another during re-optimization."""

    load_id: int
    original_driver_id: int
    new_driver_id: int
    reason: str


class OpenGapResponse(BaseModel):
    """An open time slot in a driver's schedule that an agent could fill."""

    driver_id: int
    driver_name: str
    location_city: str
    location_state: str
    equipment_type: EquipmentType
    available_from: datetime
    available_until: datetime
    gap_duration_hours: float


class UnassignedLoadResponse(BaseModel):
    """A disrupted load the engine could not place, with per-driver failures."""

    load_id: int
    attempted_driver_ids: list[int]
    constraint_failures_by_driver: dict[int, list[ConstraintCheckResult]]


class FeasibleLoadResponse(BaseModel):
    """A load_board entry that passes every hard constraint for a driver."""

    load_board_id: int
    scoring: ScoringBreakdown
    constraint_report: list[ConstraintCheckResult]


class OverrideRequest(BaseModel):
    """Body for POST /api/v1/decisions/{id}/override."""

    load_board_id: int
    reason: str


class MarketBriefResponse(BaseModel):
    """Per-gap market brief produced by the market_intel agent."""

    current_market: dict[str, Any]
    reachable_destinations: list[dict[str, Any]]
    recommendation: str
    time_pressure_pct: int


class ScoredLoadResponse(BaseModel):
    """One scored load_board candidate from the load_scout agent."""

    load_board_id: int
    load: dict[str, Any]
    scoring: dict[str, Any]
    constraint_report: list[ConstraintCheckResult]


class SelectedLoadResponse(BaseModel):
    """The single load chosen by load_scout (or override). May contain a
    repositioning recommendation if no viable load was found."""

    load_board_id: int | None = None
    load: dict[str, Any] | None = None
    scoring: dict[str, Any] | None = None
    constraint_report: list[ConstraintCheckResult] | None = None
    reasoning: str | None = None
    gap: dict[str, Any] | None = None
    recommendation: str | None = None


class ProactiveAlertResponse(BaseModel):
    """One row in the schedule_monitor scan output."""

    driver_id: int
    driver_name: str
    equipment_type: str
    gap_city: str
    gap_state: str
    available_from: str
    available_until: str
    gap_hours: float
    match_count: int
    blocked_count: int
    top_match: dict[str, Any] | None = None
    urgency: str
    alert_text: str


class DisruptionResultResponse(BaseModel):
    """Full result returned by POST /disruptions/trigger and GET /{id}/result.

    Phase 3 extended this with all the agent-output fields. Every Phase 3
    field is optional with a sensible default so Phase 2 callers and the
    legacy GET-by-id path (which reads engine-only ``reassignments_json``
    rows from before the agents shipped) still parse cleanly.
    """

    disruption_id: int
    disruption_type: DisruptionType
    triggered_at: datetime
    resolved_at: datetime | None = None
    optimized_schedule: list[ScheduleResponse]
    reassignments: list[ReassignmentEntry]
    cascade_count: int
    open_gaps: list[OpenGapResponse]
    unassigned_loads: list[UnassignedLoadResponse]
    constraint_report: list[ConstraintCheckResult]
    solve_status: str
    solve_time_ms: int
    # Phase 3 agent fields ----------------------------------------------------
    replanning_explanation: str = ""
    market_briefs: dict[str, MarketBriefResponse] = Field(default_factory=dict)
    scored_loads: list[ScoredLoadResponse] = Field(default_factory=list)
    selected_load: SelectedLoadResponse | None = None
    broker_email: str = ""
    negotiation_strategy: str = ""
    trace_log: list[dict[str, Any]] = Field(default_factory=list)
    approval_status: str = ""
    override_details: dict[str, Any] | None = None
    agent_decisions: list[AgentDecisionResponse] = Field(default_factory=list)


class Pagination(BaseModel):
    """Pagination metadata returned alongside list responses."""

    limit: int
    offset: int
    total: int


class SuccessSingle(BaseModel, Generic[T]):
    """Wraps a single resource as ``{"data": resource}`` per the API contract."""

    data: T


class SuccessList(BaseModel, Generic[T]):
    """Wraps a list resource as ``{"data": [...], "pagination": {...}}``."""

    data: list[T]
    pagination: Pagination
