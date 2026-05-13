/* eslint-disable */
/**
 * TrueMile Dispatch Intelligence — single-file React app (Phase 5).
 *
 * Architecture (.cursorrules line 87): one file, no module bundler. React,
 * ReactDOM, Babel Standalone, and Tailwind all come from CDNs at runtime.
 * Every value rendered here flows from the FastAPI backend; no hardcoded
 * operational parameters per the project rules.
 */

const { useCallback, useEffect, useMemo, useRef, useState } = React;

// ---------------------------------------------------------------------------
// Helpers + constants (top of file so every component can reach them)
// ---------------------------------------------------------------------------

// Color tokens — single source of truth for the spec's color system. Every
// red/green/yellow on screen resolves through this map so we never reach for
// `bg-red-500` ad-hoc and accidentally drift from PROJECT.md / spec.
const COLORS = {
  dedicated: "green-500",
  spot: "blue-500",
  empty: "gray-400",
  disrupted: "red-500",
  pending: "yellow-500",
  agent: "violet-500",
  warning: "orange-500",
};

// 3-letter city codes for compact load blocks per spec line 90 ("DAL → HOU").
// Falls back to the first 3 uppercased letters when the city is unmapped.
const CITY_CODES = {
  Dallas: "DAL",
  Denver: "DEN",
  "Salt Lake City": "SLC",
  Phoenix: "PHX",
  Chicago: "CHI",
  Memphis: "MEM",
  Atlanta: "ATL",
  Nashville: "BNA",
  Indianapolis: "IND",
  Portland: "PDX",
  "Los Angeles": "LAX",
  "San Antonio": "SAT",
  Houston: "HOU",
  "Kansas City": "MKC",
  "St. Louis": "STL",
  Albuquerque: "ABQ",
  "Oklahoma City": "OKC",
  Omaha: "OMA",
  Boise: "BOI",
  Reno: "RNO",
  "El Paso": "ELP",
  Tulsa: "TUL",
  "Little Rock": "LIT",
  Jackson: "JAN",
};

const cityCode = (c) => CITY_CODES[c] ?? (c ? c.slice(0, 3).toUpperCase() : "?");

const fmtRate = (n) =>
  n == null || isNaN(Number(n)) ? "—" : `$${Math.round(Number(n)).toLocaleString()}`;

const fmtRatePerMile = (n) =>
  n == null || isNaN(Number(n)) ? "—" : `$${Number(n).toFixed(2)}/mi`;

const fmtHour = (iso) => {
  if (!iso) return "?";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "?";
  const h = d.getHours();
  return `${((h + 11) % 12) + 1}${h < 12 ? "am" : "pm"}`;
};

const fmtTimeRange = (start, end) => `${fmtHour(start)}-${fmtHour(end)}`;

const fmtDay = (iso) => {
  if (!iso) return "?";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "?";
  return d.toLocaleDateString(undefined, { weekday: "short" });
};

const fmtDateTime = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
};

const fmtTraceTime = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  const ms = String(d.getMilliseconds()).padStart(3, "0");
  return `${hh}:${mm}:${ss}.${ms}`;
};

// ISO-8601 weekday: Mon=1..Sat=6, Sun=7. We render Mon-Sat (6 columns).
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const isoWeekday = (iso) => {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return null;
  const js = d.getDay(); // Sun=0..Sat=6
  return js === 0 ? 7 : js;
};

// ---------------------------------------------------------------------------
// Centralized fetch helper (Step 11 / Gap 21).
//
// Unwraps the .cursorrules envelope: { data } for single, { data, pagination }
// for lists. Throws with the backend `detail` string on non-2xx so banners
// surface helpful errors. Callers do:
//   const settings = await api("/api/v1/carrier-settings");
//   const { items } = await api("/api/v1/disruptions");
//
// The optional `_apiNetworkObserver` is invoked with `true` on every
// successful round-trip and `false` on connection failure so the App shell
// can show / hide the "Cannot connect to server" banner without every screen
// having to plumb the state through manually.
// ---------------------------------------------------------------------------
let _apiNetworkObserver = null;

async function api(path, opts = {}) {
  const init = {
    headers: { "Content-Type": "application/json", ...(opts.headers ?? {}) },
    ...opts,
  };
  if (init.body != null && typeof init.body !== "string") {
    init.body = JSON.stringify(init.body);
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (e) {
    if (_apiNetworkObserver) _apiNetworkObserver(false);
    const err = new Error("Cannot connect to server");
    err.networkError = true;
    throw err;
  }
  let payload = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }
  if (!res.ok) {
    // Server reachable but returning errors — that's still "online".
    if (_apiNetworkObserver) _apiNetworkObserver(true);
    const detail = payload?.detail ?? `${res.status} ${res.statusText}`;
    throw new Error(detail);
  }
  if (_apiNetworkObserver) _apiNetworkObserver(true);
  if (payload && Array.isArray(payload.data) && payload.pagination) {
    return { items: payload.data, pagination: payload.pagination };
  }
  return payload?.data ?? payload;
}

// ---------------------------------------------------------------------------
// Banner system (auto-dismiss + manual close per spec line 466).
// ---------------------------------------------------------------------------
function useBanners() {
  const [banners, setBanners] = useState([]);
  const idRef = useRef(0);
  const remove = useCallback((id) => {
    setBanners((b) => b.filter((x) => x.id !== id));
  }, []);
  const push = useCallback(
    (variant, message) => {
      const id = ++idRef.current;
      setBanners((b) => [...b, { id, variant, message }]);
      setTimeout(() => remove(id), 5000);
      return id;
    },
    [remove],
  );
  return {
    banners,
    push,
    remove,
    success: (m) => push("success", m),
    error: (m) => push("error", m),
    warning: (m) => push("warning", m),
    info: (m) => push("info", m),
  };
}

const BANNER_STYLES = {
  success: "bg-green-50 border-green-300 text-green-900",
  warning: "bg-yellow-50 border-yellow-300 text-yellow-900",
  error: "bg-red-50 border-red-300 text-red-900",
  info: "bg-blue-50 border-blue-300 text-blue-900",
};

function BannerStack({ banners, onClose }) {
  if (!banners.length) return null;
  return (
    <div className="fixed top-3 right-3 z-50 flex flex-col gap-2 max-w-md">
      {banners.map((b) => (
        <div
          key={b.id}
          className={`flex items-start gap-3 border px-3 py-2 rounded shadow-sm text-sm ${BANNER_STYLES[b.variant] ?? BANNER_STYLES.info}`}
          role="status"
        >
          <div className="flex-1 whitespace-pre-wrap">{b.message}</div>
          <button
            onClick={() => onClose(b.id)}
            className="text-current/60 hover:text-current"
            aria-label="Close notification"
          >
            ×
          </button>
        </div>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Tab definitions
// ---------------------------------------------------------------------------
const TABS = [
  { id: "fleet", label: "Fleet Schedule" },
  { id: "disruptions", label: "Disruptions" },
  { id: "scoring", label: "Agent Scoring" },
  { id: "broker", label: "Broker Outreach" },
  { id: "trace", label: "Trace Log" },
  { id: "evals", label: "Evaluations" },
  { id: "settings", label: "Settings" },
];

// ---------------------------------------------------------------------------
// App — root component
// ---------------------------------------------------------------------------
function App() {
  const [activeTab, setActiveTab] = useState("fleet");
  const [disruptionId, setDisruptionId] = useState(null);

  // The full DispatchState for the active disruption — populated by the
  // Disruptions panel (after trigger), the Recent Disruptions click-through,
  // and HITL actions on the Broker tab. Agent Scoring + Broker Outreach +
  // Trace Log all read from this so the screens stay in sync.
  const [decisionState, setDecisionState] = useState(null);

  // Top-level data fetched once on mount (and refetched after mutations).
  const [carrierSettings, setCarrierSettings] = useState(null);
  const [schedule, setSchedule] = useState(null);
  const [drivers, setDrivers] = useState([]);

  const [bootstrapError, setBootstrapError] = useState(null);
  const [bootstrapped, setBootstrapped] = useState(false);
  const [now, setNow] = useState(new Date());
  const [serverReachable, setServerReachable] = useState(true);
  const [unsavedSettings, setUnsavedSettings] = useState(false);

  const banners = useBanners();

  // Live clock for the header (refresh every 30s).
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 30_000);
    return () => clearInterval(t);
  }, []);

  // Track server reachability via the api() helper so a single fetch failure
  // anywhere in the app surfaces the global "Cannot connect" banner, and the
  // banner clears the moment any subsequent request succeeds.
  useEffect(() => {
    _apiNetworkObserver = (online) => setServerReachable(online);
    return () => {
      _apiNetworkObserver = null;
    };
  }, []);

  // Initial fetches — carrier settings, schedule, drivers (Step 1 spec).
  const refreshSchedule = useCallback(async () => {
    const data = await api("/api/v1/schedule");
    setSchedule(data);
  }, []);

  const refreshSettings = useCallback(async () => {
    const data = await api("/api/v1/carrier-settings");
    setCarrierSettings(data);
  }, []);

  const refreshDrivers = useCallback(async () => {
    const { items } = await api("/api/v1/drivers");
    setDrivers(items);
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        await Promise.all([
          refreshSettings(),
          refreshSchedule(),
          refreshDrivers(),
        ]);
        if (!cancelled) setBootstrapped(true);
      } catch (e) {
        if (cancelled) return;
        setBootstrapError(e.message ?? String(e));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [refreshSettings, refreshSchedule, refreshDrivers]);

  // Tab switch with the unsaved-settings guard (Step 9).
  const switchTab = useCallback(
    (next) => {
      if (next === activeTab) return;
      if (activeTab === "settings" && unsavedSettings) {
        const ok = window.confirm(
          "You have unsaved settings changes. Discard them and switch tabs?",
        );
        if (!ok) return;
        setUnsavedSettings(false);
      }
      setActiveTab(next);
    },
    [activeTab, unsavedSettings],
  );

  // Refetch the saved DispatchState for the active disruption.
  // Declared above the bootstrap-early-return so the hook count is stable
  // across the !bootstrapped → bootstrapped transition (React error #310).
  const refreshDecisionState = useCallback(async (id) => {
    if (!id) {
      setDecisionState(null);
      return null;
    }
    try {
      const data = await api(`/api/v1/decisions/${id}/state`);
      setDecisionState(data);
      return data;
    } catch (e) {
      banners.error(`Could not load decision state: ${e.message}`);
      return null;
    }
  }, [banners]);

  // Initial-load full-screen spinner (spec line 451).
  if (!bootstrapped) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-slate-50">
        <BannerStack banners={banners.banners} onClose={banners.remove} />
        <div className="flex flex-col items-center gap-3">
          <div className="h-10 w-10 rounded-full border-4 border-slate-300 border-t-slate-700 animate-spin" />
          <div className="text-slate-600 text-sm">Loading fleet data...</div>
          {bootstrapError && (
            <div className="text-red-600 text-xs max-w-md text-center">
              {bootstrapError}
            </div>
          )}
        </div>
      </div>
    );
  }

  const carrierName = carrierSettings?.company_name ?? "TrueMile Carrier";

  // Common props passed down to screens.
  const screenProps = {
    schedule,
    drivers,
    carrierSettings,
    disruptionId,
    setDisruptionId,
    decisionState,
    setDecisionState,
    refreshDecisionState,
    refreshSchedule,
    refreshSettings,
    setActiveTab: switchTab,
    banners,
    setUnsavedSettings,
  };

  return (
    <div className="min-h-screen flex flex-col">
      <BannerStack banners={banners.banners} onClose={banners.remove} />

      {!serverReachable && (
        <div className="bg-red-100 border-b border-red-300 text-red-800 text-sm px-4 py-2">
          Cannot connect to server. Please check that the backend is running on
          port 8000.
        </div>
      )}

      <header className="bg-white border-b border-slate-200 shadow-sm">
        <div className="px-6 py-3 flex items-center gap-6">
          <div className="flex items-center gap-3">
            <div className="h-8 w-8 rounded bg-slate-900 text-white flex items-center justify-center text-xs font-bold">
              TM
            </div>
            <div>
              <div className="text-base font-semibold leading-tight">
                TrueMile Dispatch Intelligence
              </div>
              <div className="text-xs text-slate-500">{carrierName}</div>
            </div>
          </div>
          <div className="flex-1" />
          <div className="text-xs text-slate-500 tabular-nums">
            {now.toLocaleString()}
          </div>
        </div>
        <nav className="px-6 flex gap-1 overflow-x-auto">
          {TABS.map((t) => {
            const active = t.id === activeTab;
            return (
              <button
                key={t.id}
                onClick={() => switchTab(t.id)}
                className={`px-3 py-2 text-sm font-medium border-b-2 -mb-px ${
                  active
                    ? "border-slate-900 text-slate-900"
                    : "border-transparent text-slate-500 hover:text-slate-800"
                }`}
              >
                {t.label}
              </button>
            );
          })}
        </nav>
      </header>

      <main className="flex-1 min-h-0 overflow-auto">
        {activeTab === "fleet" && <FleetScreen {...screenProps} />}
        {activeTab === "disruptions" && <DisruptionsScreen {...screenProps} />}
        {activeTab === "scoring" && <AgentScoringScreen {...screenProps} />}
        {activeTab === "broker" && <BrokerOutreachScreen {...screenProps} />}
        {activeTab === "trace" && <TraceLogScreen {...screenProps} />}
        {activeTab === "evals" && <EvalsScreen {...screenProps} />}
        {activeTab === "settings" && <SettingsScreen {...screenProps} />}
      </main>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Screen components live in this file to keep the single-file rule from
// PROJECT.md / .cursorrules. Each screen is a top-level function below.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Fleet Schedule
//
// Layout: fixed-width driver sidebar (220px per spec line 76) + 6-column
// Mon-Sat calendar grid. Loads bucket by `pickup_time` weekday. Click a
// block for the detailed popover.
// ---------------------------------------------------------------------------

function _hosColor(remaining) {
  if (remaining < 2) return "bg-red-500";
  if (remaining < 4) return "bg-yellow-500";
  return "bg-green-500";
}

function _statusDot(status) {
  // Spec lines 82-83: active=green, sick/breakdown=red, off_duty=gray.
  if (status === "active") return { dot: "bg-green-500", label: "Active" };
  if (status === "sick" || status === "breakdown")
    return { dot: "bg-red-500", label: status === "sick" ? "Sick" : "Breakdown" };
  return { dot: "bg-gray-400", label: "Off Duty" };
}

function _slotColorClasses(slot) {
  // Block colors per spec line 90-94.
  const status = String(slot?.status ?? "");
  const loadType = String(slot?.load?.load_type ?? "");
  if (status === "disrupted") {
    return "bg-red-500 text-white border-red-700";
  }
  if (status === "reassigned") {
    return "bg-yellow-400 text-yellow-900 border-yellow-600";
  }
  if (status === "completed") {
    return "bg-slate-200 text-slate-500 border-slate-300";
  }
  if (loadType === "spot") {
    return "bg-blue-500 text-white border-blue-700";
  }
  return "bg-green-500 text-white border-green-700"; // dedicated default
}

function DriverSidebar({ entries, settings }) {
  const target = settings?.target_weekly_miles ?? 2500;
  return (
    <aside className="w-[220px] shrink-0 border-r border-slate-200 bg-white overflow-y-auto">
      <div className="px-3 py-2 text-xs font-medium uppercase tracking-wider text-slate-500 border-b border-slate-200">
        Drivers ({entries.length})
      </div>
      <ul>
        {entries.map(({ driver, equipmentLabel }) => {
          const hosRemaining = Math.max(0, 11 - Number(driver.hos_hours_used ?? 0));
          const milesPct = Math.min(
            100,
            Math.round(
              ((driver.weekly_miles_completed ?? 0) / Math.max(1, target)) * 100,
            ),
          );
          const status = _statusDot(driver.status);
          const homeBy = (() => {
            const d = new Date(driver.home_time_deadline);
            if (isNaN(d.getTime())) return "—";
            return d.toLocaleString(undefined, {
              weekday: "short",
              hour: "numeric",
            });
          })();
          return (
            <li
              key={driver.id}
              className="px-3 py-2 border-b border-slate-100 hover:bg-slate-50"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="font-medium text-sm">{driver.name}</div>
                <div className="text-[10px] uppercase text-slate-500">
                  {equipmentLabel ?? "—"}
                </div>
              </div>
              <div className="text-xs flex items-center gap-1 mt-0.5">
                <span className={`inline-block h-2 w-2 rounded-full ${status.dot}`} />
                <span className="text-slate-600">{status.label}</span>
              </div>
              <div className="mt-1 text-xs">
                <span className="text-slate-500">HOS:</span>{" "}
                <span
                  className={`font-medium ${
                    hosRemaining < 2
                      ? "text-red-600"
                      : hosRemaining < 4
                        ? "text-yellow-700"
                        : "text-green-700"
                  }`}
                >
                  {hosRemaining.toFixed(1)}h remaining
                </span>
              </div>
              <div className="mt-1">
                <div className="flex items-center justify-between text-[11px] text-slate-500">
                  <span>Miles</span>
                  <span>
                    {Math.round(driver.weekly_miles_completed ?? 0)} / {target}
                  </span>
                </div>
                <div className="h-1.5 mt-0.5 bg-slate-100 rounded">
                  <div
                    className={`h-1.5 rounded ${_hosColor(milesPct >= 80 ? 6 : milesPct >= 50 ? 3 : 1)}`}
                    style={{ width: `${milesPct}%` }}
                  />
                </div>
              </div>
              <div className="mt-1 text-[11px] text-slate-500">
                Home by: {homeBy}
              </div>
            </li>
          );
        })}
      </ul>
    </aside>
  );
}

function LoadPopover({ slot, onClose, anchor }) {
  if (!slot || !slot.load) return null;
  const l = slot.load;
  const fields = [
    ["Route", `${l.origin_city} → ${l.dest_city}`],
    ["Pickup", fmtDateTime(l.pickup_time)],
    ["Delivery", fmtDateTime(l.delivery_time)],
    ["Rate", `${fmtRate(l.rate)} (${fmtRatePerMile(l.rate_per_mile)})`],
    ["Distance", `${Math.round(l.distance_miles)} mi`],
    ["Weight", `${Number(l.weight_lbs).toLocaleString()} lbs`],
    ["Equipment", l.equipment_required],
    ["Broker", `${l.broker_name} <${l.broker_email}>`],
    ["Status", slot.status],
  ];
  return (
    <div
      className="absolute z-30 bg-white border border-slate-200 rounded-lg shadow-xl p-3 text-xs w-72"
      style={{ top: anchor.y + 8, left: Math.max(8, anchor.x - 140) }}
      onClick={(e) => e.stopPropagation()}
    >
      <div className="flex items-start justify-between gap-2 mb-2">
        <div className="font-semibold text-slate-800">Load #{l.id}</div>
        <button
          onClick={onClose}
          aria-label="Close"
          className="text-slate-400 hover:text-slate-700"
        >
          ×
        </button>
      </div>
      <div className="grid grid-cols-1 gap-y-1">
        {fields.map(([k, v]) => (
          <div key={k} className="flex">
            <div className="w-20 text-slate-500">{k}</div>
            <div className="flex-1 text-slate-800">{v}</div>
          </div>
        ))}
      </div>
    </div>
  );
}

function CalendarGrid({
  entries,
  reassignedIds,
  pendingExtra, // { receivingDriverId, day, label, rate, time }
  onSlotClick,
}) {
  return (
    <div className="flex-1 min-w-0 overflow-x-auto">
      <div
        className="grid"
        style={{
          gridTemplateColumns: `120px repeat(${WEEKDAYS.length}, minmax(140px, 1fr))`,
        }}
      >
        {/* Header row — sticky so day labels stay visible while the grid scrolls. */}
        <div className="sticky top-0 z-10 h-9 border-b border-r border-slate-200 bg-slate-50 px-2 py-2 text-[11px] uppercase tracking-wider text-slate-500">
          Driver
        </div>
        {WEEKDAYS.map((d) => (
          <div
            key={d}
            className="sticky top-0 z-10 h-9 border-b border-slate-200 bg-slate-50 px-2 py-2 text-[11px] uppercase tracking-wider text-slate-500"
          >
            {d}
          </div>
        ))}

        {entries.map(({ driver, slotsByDay }) => (
          <React.Fragment key={driver.id}>
            <div className="border-b border-r border-slate-200 px-2 py-2 text-xs font-medium text-slate-700 flex items-center bg-white">
              {driver.name}
            </div>
            {WEEKDAYS.map((_, idx) => {
              const day = idx + 1; // ISO Mon=1..Sat=6
              const slots = slotsByDay.get(day) ?? [];
              const showPending =
                pendingExtra &&
                pendingExtra.receivingDriverId === driver.id &&
                pendingExtra.day === day;
              const hasAny = slots.length > 0 || showPending;
              return (
                <div
                  key={day}
                  className={`border-b border-slate-200 min-h-[64px] p-1 flex flex-col gap-1 ${
                    hasAny
                      ? "bg-white"
                      : "bg-gray-50 border border-dashed border-gray-300"
                  }`}
                >
                  {slots.map((slot, i) => {
                    if (!slot.load) {
                      // Empty/deadhead bar (Gap 22 — null load inside a working day).
                      return (
                        <div
                          key={`empty-${i}`}
                          className="bg-gray-200 border border-dashed border-gray-400 text-gray-600 text-[10px] px-1.5 py-1 rounded"
                        >
                          Empty
                        </div>
                      );
                    }
                    const colors = _slotColorClasses(slot);
                    const isReassigned = reassignedIds.has(slot.id);
                    return (
                      <button
                        key={slot.id}
                        onClick={(e) => {
                          e.stopPropagation();
                          onSlotClick(slot, e.clientX, e.clientY);
                        }}
                        className={`text-left text-[10px] leading-tight px-1.5 py-1 rounded border transition-all hover:shadow-md hover:-translate-y-px ${colors} ${isReassigned ? "tm-pulse ring-2 ring-yellow-500" : ""}`}
                      >
                        <div className="font-semibold tabular-nums">
                          {cityCode(slot.load.origin_city)} →{" "}
                          {cityCode(slot.load.dest_city)}
                        </div>
                        <div className="tabular-nums">
                          {fmtRate(slot.load.rate)}
                        </div>
                        <div className="tabular-nums opacity-90">
                          {fmtTimeRange(
                            slot.load.pickup_time,
                            slot.load.delivery_time,
                          )}
                        </div>
                      </button>
                    );
                  })}
                  {showPending && (
                    <div
                      className="text-left text-[10px] leading-tight px-1.5 py-1 rounded border bg-yellow-400 text-yellow-900 border-yellow-600"
                      title="Pending dispatcher approval"
                    >
                      <div className="font-semibold">{pendingExtra.label}</div>
                      <div className="tabular-nums">{pendingExtra.rate}</div>
                      <div className="tabular-nums opacity-90">
                        {pendingExtra.time}
                      </div>
                      <div className="text-[9px] uppercase tracking-wide mt-0.5">
                        Pending
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </React.Fragment>
        ))}
      </div>
    </div>
  );
}

function FleetScreen({
  schedule,
  drivers,
  carrierSettings,
  disruptionId,
  banners,
}) {
  const [popover, setPopover] = useState(null); // { slot, x, y }
  const [reassignedIds, setReassignedIds] = useState(new Set());
  const [trucks, setTrucks] = useState([]);
  const [pendingExtra, setPendingExtra] = useState(null);
  const [monitorOpen, setMonitorOpen] = useState(true);

  // Fetch trucks once for the equipment label on the sidebar.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const { items } = await api("/api/v1/trucks");
        if (!cancelled) setTrucks(items);
      } catch (e) {
        banners?.error?.(`Could not load trucks: ${e.message}`);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [banners]);

  // Fetch the current disruption state to drive the pending-approval block.
  useEffect(() => {
    let cancelled = false;
    if (!disruptionId) {
      setPendingExtra(null);
      return;
    }
    (async () => {
      try {
        const state = await api(`/api/v1/decisions/${disruptionId}/state`);
        if (cancelled) return;
        if (
          state?.approval_status === "pending" &&
          state?.selected_load?.load &&
          state?.selected_load?.gap?.driver_id != null
        ) {
          const l = state.selected_load.load;
          const day = isoWeekday(l.pickup_window_start ?? l.pickup_time);
          if (day != null && day <= 6) {
            setPendingExtra({
              receivingDriverId: state.selected_load.gap.driver_id,
              day,
              label: `${cityCode(l.origin_city)} → ${cityCode(l.dest_city)}`,
              rate: fmtRate(l.rate),
              time: fmtTimeRange(
                l.pickup_window_start ?? l.pickup_time,
                l.delivery_time,
              ),
            });
            return;
          }
        }
        setPendingExtra(null);
      } catch (e) {
        if (!cancelled) setPendingExtra(null);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [disruptionId, schedule]);

  // Close popover on outside click / Escape.
  useEffect(() => {
    const onDoc = () => setPopover(null);
    const onKey = (e) => {
      if (e.key === "Escape") setPopover(null);
    };
    window.addEventListener("click", onDoc);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("click", onDoc);
      window.removeEventListener("keydown", onKey);
    };
  }, []);

  // Pulse newly reassigned blocks for ~3s after a refresh.
  useEffect(() => {
    if (reassignedIds.size === 0) return;
    const t = setTimeout(() => setReassignedIds(new Set()), 3500);
    return () => clearTimeout(t);
  }, [reassignedIds]);

  // Build the per-driver slotsByDay map.
  const truckById = useMemo(() => {
    const m = new Map();
    for (const t of trucks) m.set(t.id, t);
    return m;
  }, [trucks]);

  const entries = useMemo(() => {
    if (!schedule?.drivers) return [];
    return schedule.drivers.map(({ driver, schedule: slots }) => {
      const slotsByDay = new Map();
      for (const slot of slots) {
        const day = isoWeekday(slot.load?.pickup_time);
        if (day == null || day > 6) continue;
        const arr = slotsByDay.get(day) ?? [];
        arr.push(slot);
        slotsByDay.set(day, arr);
      }
      const truck = truckById.get(driver.truck_id);
      return {
        driver,
        equipmentLabel: truck?.equipment_type
          ? truck.equipment_type === "dry_van"
            ? "Dry Van"
            : truck.equipment_type.charAt(0).toUpperCase() +
              truck.equipment_type.slice(1)
          : null,
        slotsByDay,
      };
    });
  }, [schedule, truckById]);

  return (
    <div className="flex h-full min-h-[600px]">
      <DriverSidebar entries={entries} settings={carrierSettings} />
      <CalendarGrid
        entries={entries}
        reassignedIds={reassignedIds}
        pendingExtra={pendingExtra}
        onSlotClick={(slot, x, y) => setPopover({ slot, x, y })}
      />
      <ScheduleMonitorPanel
        open={monitorOpen}
        onToggle={() => setMonitorOpen((v) => !v)}
        drivers={drivers}
        banners={banners}
      />
      {popover && (
        <LoadPopover
          slot={popover.slot}
          anchor={{ x: popover.x, y: popover.y }}
          onClose={() => setPopover(null)}
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Schedule Monitor (Step 10)
//
// Right-side collapsible panel on the Fleet Schedule tab. Posts to
// /schedule/monitor for a proactive scan and renders the resulting
// ProactiveAlertResponse[] as cards by urgency. "View Details" opens an
// inline modal (alerts have no disruption_id so we can't switch tabs).
// ---------------------------------------------------------------------------

const URGENCY_BADGE = {
  act_now: { label: "Act now", className: "bg-red-100 text-red-800" },
  plan_ahead: {
    label: "Plan ahead",
    className: "bg-yellow-100 text-yellow-800",
  },
  low_priority: {
    label: "Low priority",
    className: "bg-green-100 text-green-800",
  },
};

function ScheduleMonitorPanel({ open, onToggle, drivers, banners }) {
  const [scanning, setScanning] = useState(false);
  const [alerts, setAlerts] = useState([]);
  const [scanned, setScanned] = useState(false);
  const [detailAlert, setDetailAlert] = useState(null);

  const driverById = new Map(drivers.map((d) => [d.id, d]));

  const scan = async () => {
    setScanning(true);
    try {
      const { items } = await api("/api/v1/schedule/monitor", { method: "POST" });
      setAlerts(items);
      setScanned(true);
      banners.success(
        items.length
          ? `${items.length} proactive opportunit${items.length === 1 ? "y" : "ies"} detected.`
          : "No immediate opportunities detected.",
      );
    } catch (e) {
      banners.error(`Monitor scan failed: ${e.message ?? e}`);
    } finally {
      setScanning(false);
    }
  };

  return (
    <aside
      className={`shrink-0 border-l border-slate-200 bg-slate-50/60 transition-all ${open ? "w-72" : "w-10"} overflow-y-auto`}
    >
      <div className="flex items-center justify-between p-2 border-b border-slate-200 sticky top-0 bg-slate-50/90 backdrop-blur z-10">
        <button
          onClick={onToggle}
          className="text-xs text-slate-500 hover:text-slate-900"
          aria-label={open ? "Collapse monitor" : "Expand monitor"}
        >
          {open ? "◂" : "▸"}
        </button>
        {open && (
          <div className="text-xs font-semibold text-slate-700">
            Proactive Opportunities
          </div>
        )}
        {open && (
          <button
            onClick={scan}
            disabled={scanning}
            className={`text-[11px] px-2 py-1 rounded text-white ${scanning ? "bg-slate-400" : "bg-slate-900 hover:bg-slate-800"}`}
          >
            {scanning ? "Scanning..." : "Scan Now"}
          </button>
        )}
      </div>
      {open && (
        <div className="p-2 space-y-2">
          {scanning && (
            <div className="text-xs text-slate-500 italic flex items-center gap-2">
              <div className="h-3 w-3 rounded-full border-2 border-slate-300 border-t-slate-700 animate-spin" />
              Scanning for opportunities...
            </div>
          )}
          {!scanning && scanned && alerts.length === 0 && (
            <div className="text-xs text-slate-500 italic text-center px-2 py-3">
              No immediate opportunities detected. All drivers are optimally
              loaded.
            </div>
          )}
          {!scanning && !scanned && alerts.length === 0 && (
            <div className="text-xs text-slate-500 italic text-center px-2 py-3">
              Click Scan Now to look for proactive load opportunities for idle
              drivers.
            </div>
          )}
          {alerts.map((a, idx) => {
            const cfg =
              URGENCY_BADGE[a.urgency] ?? {
                label: a.urgency,
                className: "bg-slate-200 text-slate-700",
              };
            const driver = driverById.get(a.driver_id);
            return (
              <div
                key={`${a.driver_id}-${idx}`}
                className="bg-white border border-slate-200 rounded-lg p-2 text-xs space-y-1"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="font-semibold text-slate-800">
                    {driver?.name ?? a.driver_name}
                  </div>
                  <span
                    className={`text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded ${cfg.className}`}
                  >
                    {cfg.label}
                  </span>
                </div>
                <div className="text-slate-600">
                  {a.gap_city}, {a.gap_state} · {a.gap_hours.toFixed(1)}h gap
                </div>
                <div className="text-slate-700">{a.alert_text}</div>
                <div className="flex items-center justify-between text-[11px] text-slate-500">
                  <span>
                    {a.match_count} match
                    {a.match_count === 1 ? "" : "es"} · {a.blocked_count}{" "}
                    blocked
                  </span>
                  <button
                    onClick={() => setDetailAlert(a)}
                    className="text-violet-700 hover:underline"
                  >
                    View Details
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {detailAlert && (
        <AlertDetailsModal
          alert={detailAlert}
          onClose={() => setDetailAlert(null)}
          drivers={drivers}
        />
      )}
    </aside>
  );
}

function AlertDetailsModal({ alert, onClose, drivers }) {
  const driver = drivers.find((d) => d.id === alert.driver_id);
  const top = alert.top_match;
  return (
    <div
      className="fixed inset-0 z-40 bg-slate-900/40 flex items-center justify-center p-4"
      onClick={onClose}
    >
      <div
        className="bg-white rounded-lg shadow-xl max-w-lg w-full p-5 space-y-3"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between">
          <div>
            <div className="text-sm font-semibold text-slate-800">
              Proactive Alert — {driver?.name ?? alert.driver_name}
            </div>
            <div className="text-xs text-slate-500">
              {alert.gap_city}, {alert.gap_state} ·{" "}
              {alert.equipment_type?.toUpperCase()}
            </div>
          </div>
          <button
            onClick={onClose}
            className="text-slate-400 hover:text-slate-700"
          >
            ×
          </button>
        </div>

        <div className="text-xs text-slate-700">
          Available {fmtDateTime(alert.available_from)} →{" "}
          {fmtDateTime(alert.available_until)} (
          {alert.gap_hours.toFixed(1)}h)
        </div>

        <div className="text-sm text-slate-700 leading-relaxed border-l-4 border-violet-500 bg-violet-50/40 px-3 py-2">
          {alert.alert_text}
        </div>

        {top && (
          <div className="border border-slate-200 rounded p-3 text-xs space-y-1">
            <div className="text-[10px] uppercase tracking-wider text-slate-500">
              Top match
            </div>
            <div className="font-medium text-slate-800">
              {top.origin_city ?? "?"} → {top.dest_city ?? "?"}
            </div>
            <div className="grid grid-cols-2 gap-1 text-slate-600">
              <div>Rate: {fmtRate(top.rate)}</div>
              <div>$/mi: {fmtRatePerMile(top.rate_per_mile)}</div>
              <div>Distance: {Math.round(top.distance_miles ?? 0)} mi</div>
              <div>Broker: {top.broker_name ?? "—"}</div>
            </div>
          </div>
        )}

        <div className="text-[11px] text-slate-500 italic">
          To book one of these loads, head to the Disruptions tab and trigger
          the appropriate scenario.
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Disruptions panel (Step 3)
//
// Centered form (Gap 25) with type dropdown + per-type description, driver
// dropdown, conditional context inputs, progressive loading messages, and a
// Recent Disruptions table that rehydrates the active flow on click.
// ---------------------------------------------------------------------------

const DISRUPTION_TYPES = [
  {
    value: "truck_breakdown",
    label: "Truck Breakdown",
    description:
      "Driver's truck is non-operational. All remaining loads need reassignment.",
  },
  {
    value: "driver_sick",
    label: "Driver Called Sick",
    description: "Driver is unavailable. All remaining loads need reassignment.",
  },
  {
    value: "home_time_change",
    label: "Home Time Changed",
    description: "Driver needs to be home earlier than originally planned.",
  },
  {
    value: "pickup_reschedule",
    label: "Pickup Rescheduled",
    description: "A customer changed the pickup time for a specific load.",
  },
];

const PROGRESS_MESSAGES = [
  "Running optimization engine...",
  "Agents analyzing options...",
  "Generating recommendations...",
];

function _equipmentLabel(equipment) {
  if (!equipment) return "";
  if (equipment === "dry_van") return "Dry Van";
  return equipment.charAt(0).toUpperCase() + equipment.slice(1);
}

function DisruptionsScreen({
  drivers,
  schedule,
  setDisruptionId,
  refreshDecisionState,
  refreshSchedule,
  setActiveTab,
  banners,
}) {
  const [disruptionType, setDisruptionType] = useState("truck_breakdown");
  const [driverId, setDriverId] = useState("");
  const [newDeadline, setNewDeadline] = useState("");
  const [newPickupTime, setNewPickupTime] = useState("");
  const [pickupLoadId, setPickupLoadId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [progressMessage, setProgressMessage] = useState(PROGRESS_MESSAGES[0]);
  const [lastResult, setLastResult] = useState(null);
  const [recent, setRecent] = useState([]);
  const [recentError, setRecentError] = useState(null);

  // Drive the cycling progress message every 2s while submitting.
  useEffect(() => {
    if (!submitting) return;
    let i = 0;
    setProgressMessage(PROGRESS_MESSAGES[0]);
    const t = setInterval(() => {
      i = (i + 1) % PROGRESS_MESSAGES.length;
      setProgressMessage(PROGRESS_MESSAGES[i]);
    }, 2000);
    return () => clearInterval(t);
  }, [submitting]);

  // Recent disruptions list (refetched after every successful trigger).
  const fetchRecent = useCallback(async () => {
    try {
      const { items } = await api("/api/v1/disruptions");
      setRecent(items);
      setRecentError(null);
    } catch (e) {
      setRecentError(e.message ?? String(e));
    }
  }, []);

  useEffect(() => {
    fetchRecent();
  }, [fetchRecent]);

  // Truck breakdown / driver_sick don't need extra context. Reset stale fields
  // when the type changes so the body sent to the backend stays clean.
  useEffect(() => {
    setNewDeadline("");
    setNewPickupTime("");
    setPickupLoadId("");
  }, [disruptionType]);

  // Driver-scoped planned loads for the pickup_reschedule load dropdown.
  const driverPlannedLoads = useMemo(() => {
    if (!schedule?.drivers || !driverId) return [];
    const entry = schedule.drivers.find(
      (e) => String(e.driver.id) === String(driverId),
    );
    if (!entry) return [];
    return entry.schedule.filter((s) => s.status === "planned");
  }, [schedule, driverId]);

  const driverById = useMemo(() => {
    const m = new Map();
    for (const d of drivers) m.set(d.id, d);
    return m;
  }, [drivers]);

  const submit = async (e) => {
    e.preventDefault();
    if (!driverId) {
      banners.error("Pick a driver first.");
      return;
    }
    const context = {};
    if (disruptionType === "home_time_change") {
      if (!newDeadline) {
        banners.error("Pick a new home time deadline.");
        return;
      }
      context.new_deadline = new Date(newDeadline).toISOString();
    } else if (disruptionType === "pickup_reschedule") {
      if (!newPickupTime || !pickupLoadId) {
        banners.error("Pick the new pickup time and the load to reschedule.");
        return;
      }
      context.load_id = Number(pickupLoadId);
      context.new_pickup_time = new Date(newPickupTime).toISOString();
    }
    const body = {
      driver_id: Number(driverId),
      disruption_type: disruptionType,
      context,
    };
    setSubmitting(true);
    setLastResult(null);
    try {
      const result = await api("/api/v1/disruptions/trigger", {
        method: "POST",
        body,
      });
      setLastResult(result);
      setDisruptionId(result.disruption_id);
      await refreshDecisionState(result.disruption_id);
      await refreshSchedule();
      await fetchRecent();
      const cascade = result.cascade_count ?? 0;
      const drivers_affected = new Set(
        (result.reassignments ?? []).map((r) => r.new_driver_id),
      ).size;
      const reassigned = (result.reassignments ?? []).length;
      const gaps = (result.open_gaps ?? []).length;
      banners.success(
        `Disruption processed. ${drivers_affected} drivers affected, ${reassigned} loads reassigned, ${gaps} open gap${gaps === 1 ? "" : "s"} found. View details in Agent Scoring.`,
      );
    } catch (err) {
      banners.error(`Failed to trigger disruption: ${err.message ?? err}`);
    } finally {
      setSubmitting(false);
    }
  };

  const openDisruption = useCallback(
    async (id) => {
      setDisruptionId(id);
      await refreshDecisionState(id);
      setActiveTab("scoring");
    },
    [refreshDecisionState, setActiveTab, setDisruptionId],
  );

  const selectedTypeDescription = DISRUPTION_TYPES.find(
    (t) => t.value === disruptionType,
  )?.description;

  return (
    <div className="flex justify-center py-8 px-6">
      <div className="w-full max-w-2xl space-y-6">
        <div className="bg-white shadow-sm rounded-lg p-6 border border-slate-200">
          <h2 className="text-lg font-semibold text-slate-800">
            Trigger a Disruption
          </h2>
          <p className="text-xs text-slate-500 mb-4">
            Manually fire any disruption type for any driver. The optimization
            engine plus 5 agents run end-to-end and the result lands in the
            Agent Scoring tab.
          </p>

          <form onSubmit={submit} className="space-y-4">
            <div>
              <label className="block text-xs font-medium text-slate-600 mb-1">
                Disruption Type
              </label>
              <select
                value={disruptionType}
                onChange={(e) => setDisruptionType(e.target.value)}
                className="w-full rounded border border-slate-300 px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-slate-300"
                disabled={submitting}
              >
                {DISRUPTION_TYPES.map((t) => (
                  <option key={t.value} value={t.value}>
                    {t.label}
                  </option>
                ))}
              </select>
              {selectedTypeDescription && (
                <p className="text-[11px] text-slate-500 mt-1 italic">
                  {selectedTypeDescription}
                </p>
              )}
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-600 mb-1">
                Affected Driver
              </label>
              <select
                value={driverId}
                onChange={(e) => setDriverId(e.target.value)}
                className="w-full rounded border border-slate-300 px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-slate-300"
                disabled={submitting}
              >
                <option value="">Select a driver…</option>
                {drivers.map((d) => (
                  <option key={d.id} value={d.id}>
                    {d.name} — {d.current_city}, {d.current_state} (
                    {_equipmentLabel(_equipmentForDriver(d, schedule))})
                  </option>
                ))}
              </select>
            </div>

            {disruptionType === "home_time_change" && (
              <div>
                <label className="block text-xs font-medium text-slate-600 mb-1">
                  New Home Time Deadline
                </label>
                <input
                  type="datetime-local"
                  value={newDeadline}
                  onChange={(e) => setNewDeadline(e.target.value)}
                  className="w-full rounded border border-slate-300 px-3 py-2 text-sm"
                  disabled={submitting}
                />
              </div>
            )}

            {disruptionType === "pickup_reschedule" && (
              <>
                <div>
                  <label className="block text-xs font-medium text-slate-600 mb-1">
                    Affected Load
                  </label>
                  <select
                    value={pickupLoadId}
                    onChange={(e) => setPickupLoadId(e.target.value)}
                    className="w-full rounded border border-slate-300 px-3 py-2 text-sm"
                    disabled={submitting || !driverId}
                  >
                    <option value="">
                      {driverId
                        ? "Select a planned load…"
                        : "Select a driver first"}
                    </option>
                    {driverPlannedLoads.map((slot) => (
                      <option key={slot.id} value={slot.load.id}>
                        Load #{slot.load.id} — {slot.load.origin_city} →{" "}
                        {slot.load.dest_city} ({fmtDateTime(slot.load.pickup_time)})
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="block text-xs font-medium text-slate-600 mb-1">
                    New Pickup Time
                  </label>
                  <input
                    type="datetime-local"
                    value={newPickupTime}
                    onChange={(e) => setNewPickupTime(e.target.value)}
                    className="w-full rounded border border-slate-300 px-3 py-2 text-sm"
                    disabled={submitting}
                  />
                </div>
              </>
            )}

            <div className="pt-2">
              <button
                type="submit"
                disabled={submitting}
                className={`w-full px-4 py-2 rounded text-sm font-semibold text-white ${
                  submitting
                    ? "bg-slate-400 cursor-not-allowed"
                    : "bg-slate-900 hover:bg-slate-800"
                }`}
              >
                {submitting ? progressMessage : "Trigger Disruption"}
              </button>
              {submitting && (
                <p className="text-[11px] text-slate-500 mt-2 text-center">
                  This usually takes 4-12 seconds while the engine and 5 agents
                  run.
                </p>
              )}
            </div>
          </form>
        </div>

        {lastResult && !submitting && (
          <div className="bg-green-50 border border-green-200 rounded-lg p-4 text-sm text-green-900 flex items-start justify-between gap-4">
            <div>
              <div className="font-semibold">
                Disruption #{lastResult.disruption_id} processed.
              </div>
              <div className="text-xs mt-1">
                {(lastResult.reassignments ?? []).length} loads reassigned,{" "}
                {lastResult.cascade_count ?? 0} cascade event
                {lastResult.cascade_count === 1 ? "" : "s"},{" "}
                {(lastResult.open_gaps ?? []).length} open gap
                {(lastResult.open_gaps ?? []).length === 1 ? "" : "s"}.
              </div>
            </div>
            <button
              onClick={() => setActiveTab("scoring")}
              className="text-xs font-semibold bg-green-600 text-white px-3 py-1.5 rounded hover:bg-green-700"
            >
              View details
            </button>
          </div>
        )}

        <div className="bg-white shadow-sm rounded-lg p-4 border border-slate-200">
          <h3 className="text-sm font-semibold text-slate-700 mb-3">
            Recent Disruptions
          </h3>
          {recentError && (
            <div className="text-xs text-red-600 mb-2">{recentError}</div>
          )}
          {recent.length === 0 && !recentError && (
            <div className="text-xs text-slate-500">
              No disruptions triggered yet — fire one above to see results here.
            </div>
          )}
          {recent.length > 0 && (
            <div className="overflow-x-auto">
              <table className="min-w-full text-xs">
                <thead className="text-slate-500 uppercase text-[10px]">
                  <tr>
                    <th className="text-left py-1 pr-3">When</th>
                    <th className="text-left py-1 pr-3">Type</th>
                    <th className="text-left py-1 pr-3">Driver</th>
                    <th className="text-right py-1 pr-3">Cascade</th>
                    <th className="text-left py-1">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {recent.map((r) => {
                    const driver = driverById.get(r.driver_id);
                    const status = r.resolved_at ? "Resolved" : "Pending";
                    return (
                      <tr
                        key={r.id}
                        onClick={() => openDisruption(r.id)}
                        className="border-t border-slate-100 hover:bg-slate-50 cursor-pointer"
                      >
                        <td className="py-1.5 pr-3 text-slate-700">
                          {fmtDateTime(r.triggered_at)}
                        </td>
                        <td className="py-1.5 pr-3 capitalize">
                          {String(r.disruption_type).replace(/_/g, " ")}
                        </td>
                        <td className="py-1.5 pr-3">
                          {driver?.name ?? `#${r.driver_id}`}
                        </td>
                        <td className="py-1.5 pr-3 text-right tabular-nums">
                          {r.cascade_count}
                        </td>
                        <td className="py-1.5">
                          <span
                            className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
                              status === "Resolved"
                                ? "bg-green-100 text-green-800"
                                : "bg-yellow-100 text-yellow-800"
                            }`}
                          >
                            {status}
                          </span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

// Resolve a driver's equipment_type from the schedule (for the dropdown label).
function _equipmentForDriver(driver, schedule) {
  if (!schedule?.drivers) return null;
  const entry = schedule.drivers.find((e) => e.driver.id === driver.id);
  if (!entry || !entry.schedule.length) return null;
  return entry.schedule[0].load?.equipment_required ?? null;
}

// ---------------------------------------------------------------------------
// Agent Scoring tab (Steps 4 + 5)
//
// Top sub-section: Re-optimization (Schedule Re-optimization header, cascade
// summary, reassignment table, replanning explanation, constraint panel).
// Bottom sub-section: Agent Load Scoring (gap card, market intel, guardrail
// summary, scored loads table, profitability banner, reasoning).
// ---------------------------------------------------------------------------

function _solveStatusBadge(status) {
  if (status === "optimal")
    return { className: "bg-green-100 text-green-800", text: "Optimal" };
  if (status === "feasible")
    return {
      className: "bg-yellow-100 text-yellow-800",
      text: "Feasible",
    };
  return {
    className: "bg-slate-200 text-slate-700",
    text: status ?? "—",
  };
}

function _statCard(label, value, accent = "slate") {
  const colorMap = {
    slate: "bg-slate-50 border-slate-200 text-slate-700",
    green: "bg-green-50 border-green-200 text-green-800",
    yellow: "bg-yellow-50 border-yellow-200 text-yellow-800",
    red: "bg-red-50 border-red-200 text-red-800",
    blue: "bg-blue-50 border-blue-200 text-blue-800",
  };
  return (
    <div
      key={label}
      className={`rounded-lg border px-3 py-2 ${colorMap[accent] ?? colorMap.slate}`}
    >
      <div className="text-[11px] uppercase tracking-wider opacity-70">
        {label}
      </div>
      <div className="text-lg font-semibold tabular-nums">{value}</div>
    </div>
  );
}

function ReoptimizationBlock({ state, drivers }) {
  const [openConstraints, setOpenConstraints] = useState(false);
  if (!state) return null;
  const reassignments = state.reassignments ?? [];
  const open_gaps = state.open_gaps ?? [];
  const guardrail_results = state.guardrail_results ?? state.guardrails ?? [];
  const constraint_report = state.constraint_report ?? [];
  const driverById = new Map(drivers.map((d) => [d.id, d]));
  const driversAffected = new Set(
    reassignments
      .flatMap((r) => [r.original_driver_id, r.new_driver_id])
      .filter((x) => x != null),
  ).size;

  const constraintsAllPassed = constraint_report.every((c) => c.passed);
  const constraintWarningCount = constraint_report.filter(
    (c) => !c.passed,
  ).length;

  const cascadeWarnings = guardrail_results.filter(
    (g) => g.name === "cascade_impact" && g.passed === false,
  );

  const solveBadge = _solveStatusBadge(state.solve_status);

  return (
    <section className="bg-white border border-slate-200 rounded-lg p-5 space-y-4">
      <div className="flex items-center gap-3">
        <h2 className="text-lg font-semibold text-slate-800">
          Schedule Re-optimization
        </h2>
        <span
          className={`text-xs font-medium px-2 py-0.5 rounded ${solveBadge.className}`}
        >
          {solveBadge.text}
        </span>
        {typeof state.solve_time_ms === "number" && (
          <span className="text-xs text-slate-500">
            Solved in {(state.solve_time_ms / 1000).toFixed(2)}s
          </span>
        )}
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        {_statCard("Drivers Affected", driversAffected)}
        {_statCard("Loads Reassigned", reassignments.length)}
        {_statCard(
          "Open Gaps",
          open_gaps.length,
          open_gaps.length > 0 ? "yellow" : "slate",
        )}
        {_statCard(
          "Constraints",
          constraintsAllPassed
            ? "All passed ✓"
            : `${constraintWarningCount} warnings`,
          constraintsAllPassed ? "green" : "yellow",
        )}
      </div>

      <div>
        <h3 className="text-sm font-semibold text-slate-700 mb-2">
          Reassignments
        </h3>
        {reassignments.length === 0 ? (
          <div className="text-xs text-slate-500">
            No reassignments — engine kept the schedule intact.
          </div>
        ) : (
          <table className="min-w-full text-xs">
            <thead className="text-[10px] uppercase tracking-wider text-slate-500">
              <tr>
                <th className="text-left py-1 pr-3">Load</th>
                <th className="text-left py-1 pr-3">Route</th>
                <th className="text-left py-1 pr-3">Original</th>
                <th />
                <th className="text-left py-1 pr-3">New</th>
                <th className="text-left py-1">Reason</th>
              </tr>
            </thead>
            <tbody>
              {reassignments.map((r, idx) => {
                const cascadeFlag = cascadeWarnings.some((g) => {
                  const detail = g.raw_results ?? g.details ?? g;
                  return (
                    Array.isArray(detail?.affected_load_ids) &&
                    detail.affected_load_ids.includes(r.load_id)
                  );
                });
                const rowColor = cascadeFlag
                  ? "bg-yellow-50"
                  : "bg-green-50/40";
                return (
                  <tr
                    key={r.load_id ?? idx}
                    className={`border-t border-slate-100 ${rowColor}`}
                  >
                    <td className="py-1.5 pr-3 tabular-nums">
                      #{r.load_id}
                    </td>
                    <td className="py-1.5 pr-3">
                      {cityCode(r.origin_city)} → {cityCode(r.dest_city)}
                    </td>
                    <td className="py-1.5 pr-3">
                      {driverById.get(r.original_driver_id)?.name ??
                        `#${r.original_driver_id}`}
                    </td>
                    <td className="py-1.5 pr-1 text-slate-400">→</td>
                    <td className="py-1.5 pr-3 font-medium">
                      {driverById.get(r.new_driver_id)?.name ??
                        `#${r.new_driver_id}`}
                    </td>
                    <td className="py-1.5 text-slate-600 italic">
                      {r.reason ?? "—"}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>

      {state.replanning_explanation ? (
        <div className="border-l-4 border-violet-500 bg-violet-50/50 px-3 py-2 text-xs text-slate-700 leading-relaxed whitespace-pre-wrap">
          <div className="text-[10px] uppercase tracking-wider text-violet-700 font-medium mb-1">
            Replanning Analyst
          </div>
          {state.replanning_explanation}
        </div>
      ) : null}

      <div>
        <button
          onClick={() => setOpenConstraints((v) => !v)}
          className="text-xs font-medium text-slate-600 hover:text-slate-900"
        >
          {openConstraints ? "Hide" : "Show"} constraint satisfaction (
          {constraint_report.length})
        </button>
        {openConstraints && (
          <ul className="mt-2 text-xs space-y-1">
            {constraint_report.map((c, idx) => (
              <li key={idx} className="flex items-start gap-2">
                <span className={c.passed ? "text-green-700" : "text-red-700"}>
                  {c.passed ? "✓" : "✗"}
                </span>
                <span className="font-medium text-slate-700">
                  {c.constraint_name}:
                </span>
                <span className="text-slate-600">{c.explanation}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

function _scoreColor(value) {
  if (value >= 70) return "bg-green-500";
  if (value >= 40) return "bg-yellow-500";
  return "bg-red-500";
}

function SubScoreBar({ label, value }) {
  const v = Math.max(0, Math.min(100, Number(value) || 0));
  return (
    <div className="space-y-0.5">
      <div className="flex items-center justify-between text-[10px] text-slate-500">
        <span>{label}</span>
        <span className="tabular-nums text-slate-700">
          {Math.round(v)}
        </span>
      </div>
      <div className="h-[3px] w-full rounded bg-slate-100 overflow-hidden">
        <div
          className={`h-[3px] ${_scoreColor(v)}`}
          style={{ width: `${v}%` }}
        />
      </div>
    </div>
  );
}

function GapCard({ selectedLoad, drivers }) {
  const gap = selectedLoad?.gap;
  if (!gap || Object.keys(gap).length === 0) return null;
  const driver = drivers.find((d) => d.id === gap.driver_id);
  return (
    <div className="bg-white border border-slate-200 rounded-lg p-4 space-y-1">
      <div className="text-[11px] uppercase tracking-wider text-slate-500">
        Open Gap
      </div>
      <div className="text-sm font-semibold text-slate-800">
        {driver?.name ?? `Driver #${gap.driver_id}`} —{" "}
        {gap.location_city ?? gap.gap_city ?? "?"}
        {gap.location_state ? `, ${gap.location_state}` : ""}
      </div>
      <div className="text-xs text-slate-600">
        Available {fmtDateTime(gap.available_from)} → {fmtDateTime(gap.available_until)}
      </div>
      <div className="text-xs text-slate-600">
        Equipment: {_equipmentLabel(gap.equipment_type)} • Window:{" "}
        {Number(gap.gap_duration_hours ?? gap.gap_hours ?? 0).toFixed(1)}h
      </div>
    </div>
  );
}

function MarketIntelCard({ briefs, selectedLoad }) {
  const gap = selectedLoad?.gap ?? {};
  const cityKey = gap.location_city ?? gap.gap_city ?? null;
  // Briefs in DispatchState are keyed by `{driver_id}_{available_from}` (see
  // backend/agents/market_intel.py). Compose the key, fall back to
  // matching by current_market.city, then finally to the city itself.
  const composedKey =
    gap.driver_id != null && gap.available_from
      ? `${gap.driver_id}_${gap.available_from}`
      : null;
  let brief = null;
  if (composedKey && briefs?.[composedKey]) {
    brief = briefs[composedKey];
  } else if (cityKey && briefs?.[cityKey]) {
    brief = briefs[cityKey];
  } else if (cityKey && briefs) {
    brief =
      Object.values(briefs).find(
        (b) => b?.current_market?.city === cityKey,
      ) ?? null;
  }
  if (!brief) {
    return (
      <div className="bg-white border border-slate-200 rounded-lg p-4 text-xs text-slate-500">
        Market intel unavailable for the gap city.
      </div>
    );
  }
  const market = brief.current_market ?? {};
  const peakEnd = market.peak_hours_end;
  let pastPeak = false;
  if (peakEnd) {
    const now = new Date();
    const [h, m] = String(peakEnd).split(":").map((n) => Number(n));
    if (!isNaN(h)) {
      const peak = new Date(now);
      peak.setHours(h, isNaN(m) ? 0 : m, 0, 0);
      pastPeak = now.getTime() > peak.getTime();
    }
  }
  return (
    <div className="bg-white border border-slate-200 rounded-lg p-4 space-y-2">
      <div className="flex items-start justify-between gap-2">
        <div>
          <div className="text-[11px] uppercase tracking-wider text-slate-500">
            Market Intelligence — {cityKey}
          </div>
          <div className="text-sm font-semibold text-slate-800">
            Capacity score: {market.capacity_score ?? "—"}/10
          </div>
        </div>
        {pastPeak && (
          <span className="text-[10px] uppercase tracking-wide bg-yellow-100 text-yellow-800 px-2 py-0.5 rounded">
            Past peak
          </span>
        )}
      </div>
      <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-slate-700">
        <div>
          Avg outbound: {fmtRatePerMile(market.avg_outbound_rate_per_mile)}
        </div>
        <div>
          Daily loads: {market.avg_loads_available_daily ?? "—"}
        </div>
        <div>
          Peak: {market.peak_hours_start ?? "—"}-{market.peak_hours_end ?? "—"}
        </div>
        <div>
          Capacity drop: {market.capacity_drop_after_peak_pct ?? "—"}%
        </div>
      </div>
      {brief.recommendation && (
        <div className="border-l-4 border-violet-500 bg-violet-50/50 px-3 py-2 text-xs text-slate-700 leading-relaxed">
          {brief.recommendation}
        </div>
      )}
    </div>
  );
}

function GuardrailSummary({ state, traceRows, scoredCount }) {
  const guardrailResults = state.guardrail_results ?? state.guardrails ?? [];
  const hardConstraint = guardrailResults.find(
    (g) => g.name === "hard_constraint" || g.name === "g1_hard_constraints",
  );
  const blockedCount =
    hardConstraint?.raw_results?.blocked_count ??
    hardConstraint?.details?.blocked_count ??
    null;
  const scannedCount =
    hardConstraint?.raw_results?.scanned_count ??
    hardConstraint?.details?.scanned_count ??
    null;
  const blockedTraces = traceRows.filter(
    (t) => t.event_type === "blocked" && t.component === "load_scout",
  );
  const [open, setOpen] = useState(false);
  return (
    <div className="bg-slate-50 border border-slate-200 rounded-lg p-3 text-xs text-slate-700">
      <div className="flex items-center justify-between">
        <div>
          <span className="font-semibold">Guardrails:</span>{" "}
          {scannedCount != null ? `${scannedCount} scanned` : "—"} •{" "}
          {blockedCount != null ? `${blockedCount} blocked` : "—"} •{" "}
          {scoredCount} scored
        </div>
        {blockedTraces.length > 0 && (
          <button
            onClick={() => setOpen((v) => !v)}
            className="text-[11px] underline text-slate-600 hover:text-slate-900"
          >
            {open ? "Hide" : "Show"} blocked ({blockedTraces.length})
          </button>
        )}
      </div>
      {open && blockedTraces.length > 0 && (
        <ul className="mt-2 space-y-1 text-[11px] text-slate-600">
          {blockedTraces.map((t) => (
            <li key={t.id} className="flex items-start gap-2">
              <span className="text-red-600">•</span>
              <span>{t.message}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function ProfitabilityBanner({ guardrailResults }) {
  const floor = guardrailResults.find(
    (g) =>
      (g.name === "profitability_floor" || g.name === "g2_profitability") &&
      g.passed === false,
  );
  if (!floor) return null;
  const rec =
    floor.repositioning_recommendation ??
    floor.raw_results?.repositioning_recommendation ??
    floor.details?.repositioning_recommendation ??
    null;
  return (
    <div className="bg-yellow-50 border border-yellow-300 rounded-lg p-3 text-sm text-yellow-900">
      <div className="font-semibold">Profitability floor not met.</div>
      <div className="text-xs mt-1">
        Best load scored below the configured floor. Recommendation:
        {rec
          ? ` reposition to ${rec.dest_city ?? rec.destination_city ?? "a stronger market"} (market score ${rec.market_score ?? rec.market_capacity_score ?? "—"}).`
          : " consider repositioning to a stronger market."}
      </div>
    </div>
  );
}

function ScoredLoadsTable({ scoredLoads }) {
  if (!scoredLoads || scoredLoads.length === 0) {
    return (
      <div className="bg-white border border-slate-200 rounded-lg p-4 text-xs text-slate-500">
        No viable loads scored for this gap.
      </div>
    );
  }
  // Already sorted by final_score in load_scout; sort defensively.
  const sorted = [...scoredLoads].sort(
    (a, b) =>
      (b.scoring?.final_score ?? 0) - (a.scoring?.final_score ?? 0),
  );
  return (
    <div className="bg-white border border-slate-200 rounded-lg overflow-x-auto">
      <table className="min-w-full text-xs">
        <thead className="bg-slate-50 text-[10px] uppercase tracking-wider text-slate-500">
          <tr>
            <th className="text-left py-2 px-3">#</th>
            <th className="text-left py-2 px-3">Route</th>
            <th className="text-right py-2 px-3">Rate</th>
            <th className="text-right py-2 px-3">$/mi</th>
            <th className="text-right py-2 px-3">Deadhead</th>
            <th className="text-right py-2 px-3">Final</th>
            <th className="text-left py-2 px-3 w-44">Market</th>
            <th className="text-left py-2 px-3 w-44">Time of day</th>
            <th className="text-left py-2 px-3 w-44">Deadhead penalty</th>
            <th className="text-left py-2 px-3 w-44">Mile fairness</th>
            <th className="text-left py-2 px-3 w-44">Rest buffer</th>
          </tr>
        </thead>
        <tbody>
          {sorted.map((s, idx) => {
            const sc = s.scoring ?? {};
            const subs = sc.sub_scores ?? {};
            const warnings = sc.warnings ?? [];
            const rateSanity = warnings.find(
              (w) => w.kind === "rate_sanity" || w.name === "rate_sanity",
            );
            const final = sc.final_score ?? 0;
            const load = s.load ?? {};
            return (
              <tr
                key={s.load_board_id ?? idx}
                className="border-t border-slate-100 hover:bg-slate-50"
              >
                <td className="py-2 px-3 tabular-nums">
                  {idx === 0 ? <span>★ 1</span> : idx + 1}
                </td>
                <td className="py-2 px-3">
                  {cityCode(load.origin_city)} → {cityCode(load.dest_city)}
                  <div className="text-[10px] text-slate-500">
                    {load.broker_name}
                  </div>
                </td>
                <td className="py-2 px-3 text-right tabular-nums">
                  <span className="inline-flex items-center gap-1">
                    {fmtRate(load.rate)}
                    {rateSanity && (
                      <span
                        title={`Below market by ${rateSanity.below_market_pct ?? "?"}%`}
                        className="text-yellow-600"
                      >
                        ⚠
                      </span>
                    )}
                  </span>
                </td>
                <td className="py-2 px-3 text-right tabular-nums">
                  {fmtRatePerMile(load.rate_per_mile)}
                </td>
                <td className="py-2 px-3 text-right tabular-nums">
                  {Math.round(sc.deadhead_miles ?? 0)} mi
                </td>
                <td className="py-2 px-3 text-right tabular-nums font-semibold text-slate-800">
                  {Math.round(final)}
                </td>
                {[
                  "market_positioning",
                  "time_of_day",
                  "deadhead_penalty",
                  "mile_fairness",
                  "rest_buffer",
                ].map((k) => (
                  <td key={k} className="py-2 px-3">
                    <SubScoreBar label="" value={subs[k] ?? 0} />
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function ReasoningPanel({ reasoning }) {
  if (!reasoning) return null;
  return (
    <div className="border-l-4 border-violet-500 bg-violet-50/50 px-3 py-2 text-xs text-slate-700 leading-relaxed whitespace-pre-wrap max-w-[80ch]">
      <div className="text-[10px] uppercase tracking-wider text-violet-700 font-medium mb-1">
        Load Scout Reasoning
      </div>
      {reasoning}
    </div>
  );
}

function AgentScoringScreen({
  decisionState,
  refreshDecisionState,
  disruptionId,
  drivers,
  banners,
}) {
  const [traceRows, setTraceRows] = useState([]);

  useEffect(() => {
    if (!disruptionId) {
      setTraceRows([]);
      return;
    }
    let cancelled = false;
    refreshDecisionState(disruptionId);
    (async () => {
      try {
        const { items } = await api(
          `/api/v1/trace-log?disruption_id=${disruptionId}`,
        );
        if (!cancelled) setTraceRows(items);
      } catch (e) {
        if (!cancelled) setTraceRows([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [disruptionId, refreshDecisionState]);

  if (!disruptionId) {
    return (
      <div className="p-8 text-sm text-slate-500 max-w-3xl mx-auto">
        No disruption selected. Trigger one from the Disruptions tab or click a
        row in Recent Disruptions to see scoring details here.
      </div>
    );
  }

  if (!decisionState) {
    return (
      <div className="p-8 flex items-center gap-3 text-sm text-slate-500">
        <div className="h-4 w-4 rounded-full border-2 border-slate-300 border-t-slate-700 animate-spin" />
        Loading decision state…
      </div>
    );
  }

  const guardrailResults =
    decisionState.guardrail_results ?? decisionState.guardrails ?? [];
  const scoredLoads = decisionState.scored_loads ?? [];
  const selectedLoad = decisionState.selected_load;

  return (
    <div className="p-6 space-y-5 max-w-7xl mx-auto">
      <ReoptimizationBlock state={decisionState} drivers={drivers} />

      <section className="bg-white border border-slate-200 rounded-lg p-5 space-y-4">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-slate-800">
            Agent Load Scoring
          </h2>
          <span className="text-xs text-slate-500">
            Disruption #{disruptionId}
          </span>
        </div>

        {selectedLoad?.gap && Object.keys(selectedLoad.gap).length > 0 && (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            <GapCard selectedLoad={selectedLoad} drivers={drivers} />
            <MarketIntelCard
              briefs={decisionState.market_briefs ?? {}}
              selectedLoad={selectedLoad}
            />
          </div>
        )}

        <GuardrailSummary
          state={decisionState}
          traceRows={traceRows}
          scoredCount={scoredLoads.length}
        />

        <ProfitabilityBanner guardrailResults={guardrailResults} />

        <ScoredLoadsTable scoredLoads={scoredLoads} />

        <ReasoningPanel reasoning={selectedLoad?.reasoning} />

        {decisionState.approval_status === "no_viable_options" && (
          <div className="bg-slate-50 border border-slate-200 rounded-lg p-3 text-xs text-slate-600">
            <span className="font-semibold">No viable load.</span> The agent
            could not find any load that passed all guardrails for this gap.
            Check the Reasoning panel above for the recommendation.
          </div>
        )}
      </section>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Broker Outreach (Step 6)
//
// Renders the email preview, negotiation strategy, the three HITL action
// buttons (Approve / Edit / Reject), and the override section.
// ---------------------------------------------------------------------------

const APPROVAL_BADGES = {
  pending: { label: "Pending", className: "bg-yellow-100 text-yellow-800" },
  approved: { label: "Approved", className: "bg-green-100 text-green-800" },
  rejected: { label: "Rejected", className: "bg-red-100 text-red-800" },
  override: { label: "Override", className: "bg-orange-100 text-orange-800" },
  exhausted: {
    label: "Exhausted",
    className: "bg-slate-300 text-slate-800",
  },
  no_viable_options: {
    label: "No viable options",
    className: "bg-slate-300 text-slate-800",
  },
};

function ApprovalBadge({ status }) {
  const cfg =
    APPROVAL_BADGES[status] ?? {
      label: status ?? "—",
      className: "bg-slate-200 text-slate-700",
    };
  return (
    <span
      className={`text-[10px] uppercase tracking-wide px-2 py-0.5 rounded font-medium ${cfg.className}`}
    >
      {cfg.label}
    </span>
  );
}

function _splitEmail(raw) {
  if (!raw) return { subject: "", body: "" };
  // If the LLM emitted a leading `Subject: ...` line strip it as the subject.
  const lines = raw.split(/\r?\n/);
  if (lines.length && /^subject\s*:/i.test(lines[0])) {
    return {
      subject: lines[0].replace(/^subject\s*:\s*/i, "").trim(),
      body: lines.slice(1).join("\n").replace(/^\s*\n/, ""),
    };
  }
  // Otherwise split on the first blank line.
  const parts = raw.split(/\n\s*\n/);
  if (parts.length === 1) {
    return { subject: "", body: raw };
  }
  // Use the first paragraph as the subject only when it's short (<= 80 chars).
  if (parts[0].length <= 80) {
    return { subject: parts[0].trim(), body: parts.slice(1).join("\n\n") };
  }
  return { subject: "", body: raw };
}

function _highlightComparison(text) {
  if (!text) return null;
  const tokens = text.split(/(ABOVE market|BELOW market|above market|below market)/i);
  return tokens.map((tok, idx) => {
    const lower = tok.toLowerCase();
    if (lower === "above market") {
      return (
        <span
          key={idx}
          className="bg-green-100 text-green-800 px-1 rounded font-medium"
        >
          {tok}
        </span>
      );
    }
    if (lower === "below market") {
      // Detect the magnitude on the surrounding context to choose color.
      const ctxStart = Math.max(0, text.toLowerCase().indexOf(lower) - 40);
      const ctx = text.slice(ctxStart, ctxStart + 60);
      const m = ctx.match(/([\d.]+)\s*%/);
      const pct = m ? Number(m[1]) : 0;
      const cls =
        pct >= 10
          ? "bg-red-100 text-red-800"
          : "bg-yellow-100 text-yellow-800";
      return (
        <span key={idx} className={`${cls} px-1 rounded font-medium`}>
          {tok}
        </span>
      );
    }
    return <React.Fragment key={idx}>{tok}</React.Fragment>;
  });
}

function BrokerOutreachScreen({
  decisionState,
  disruptionId,
  refreshDecisionState,
  refreshSchedule,
  banners,
  drivers,
}) {
  const [editingBody, setEditingBody] = useState(false);
  const [editedBody, setEditedBody] = useState("");
  const [overrideOpen, setOverrideOpen] = useState(false);
  const [overrideLoadId, setOverrideLoadId] = useState("");
  const [overrideReason, setOverrideReason] = useState("");
  const [actionInFlight, setActionInFlight] = useState(null);

  const { subject, body } = _splitEmail(decisionState?.broker_email);
  // Reset the edit buffer whenever the email or active disruption changes.
  useEffect(() => {
    setEditedBody(body);
    setEditingBody(false);
  }, [body, disruptionId]);

  if (!disruptionId) {
    return (
      <div className="p-8 text-sm text-slate-500 max-w-3xl mx-auto">
        No disruption selected. Trigger one from the Disruptions tab to see the
        broker outreach for the recommended load.
      </div>
    );
  }
  if (!decisionState) {
    return (
      <div className="p-8 text-sm text-slate-500">Loading decision state…</div>
    );
  }

  const selected = decisionState.selected_load;
  const approvalStatus = decisionState.approval_status ?? "";
  const scoredLoads = decisionState.scored_loads ?? [];

  const noPick =
    !selected?.load ||
    approvalStatus === "no_viable_options" ||
    approvalStatus === "exhausted";

  const handle = async (action, body) => {
    setActionInFlight(action);
    try {
      const path =
        action === "override"
          ? `/api/v1/decisions/${disruptionId}/override`
          : `/api/v1/decisions/${disruptionId}/${action}`;
      const result = await api(path, { method: "POST", body });
      // Refresh canonical state + schedule grid.
      await refreshDecisionState(disruptionId);
      await refreshSchedule();
      if (action === "approve") {
        banners.success("Load booked successfully. Schedule updated.");
      } else if (action === "reject") {
        banners.info(
          result.approval_status === "exhausted"
            ? "All scored loads rejected. No alternatives remain."
            : "Load rejected. Showing the next-best option.",
        );
      } else if (action === "override") {
        banners.success(
          "Override applied. Schedule updated with the dispatcher pick.",
        );
        setOverrideOpen(false);
        setOverrideLoadId("");
        setOverrideReason("");
      }
    } catch (e) {
      banners.error(`${action} failed: ${e.message ?? e}`);
    } finally {
      setActionInFlight(null);
    }
  };

  return (
    <div className="p-6 max-w-5xl mx-auto space-y-5">
      <div className="flex items-center gap-3">
        <h2 className="text-lg font-semibold text-slate-800">
          Broker Outreach
        </h2>
        <ApprovalBadge status={approvalStatus} />
        <span className="text-xs text-slate-500">
          Disruption #{disruptionId}
        </span>
      </div>

      {noPick ? (
        <div className="bg-slate-50 border border-slate-200 rounded-lg p-4 text-sm text-slate-600">
          {approvalStatus === "exhausted"
            ? "All scored loads were rejected. No alternatives remain."
            : "No viable load was found for this gap. Use the Override panel below to book a load_board entry directly, or reposition the driver."}
        </div>
      ) : (
        <>
          <section className="bg-white border border-slate-200 rounded-lg overflow-hidden">
            <div className="px-4 py-2 border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-700">
              Broker Email
            </div>
            <div className="divide-y divide-slate-100 text-sm">
              <div className="flex px-4 py-2">
                <span className="w-20 text-slate-500 text-xs">To</span>
                <span className="text-slate-800">
                  {selected?.load?.broker_name ?? "Broker"} &lt;
                  {selected?.load?.broker_email ?? "—"}&gt;
                </span>
              </div>
              <div className="flex px-4 py-2">
                <span className="w-20 text-slate-500 text-xs">Subject</span>
                <span className="text-slate-800">
                  {subject ||
                    `Coverage inquiry — Load LB${selected?.load?.id ?? "?"} (${selected?.load?.origin_city ?? "?"} → ${selected?.load?.dest_city ?? "?"})`}
                </span>
              </div>
              <div className="px-4 py-3">
                <div className="text-xs text-slate-500 mb-1">Body</div>
                {editingBody ? (
                  <textarea
                    value={editedBody}
                    onChange={(e) => setEditedBody(e.target.value)}
                    rows={8}
                    className="w-full text-sm font-mono border border-slate-300 rounded p-2 focus:outline-none focus:ring-2 focus:ring-slate-300"
                  />
                ) : (
                  <pre className="whitespace-pre-wrap font-mono text-[13px] text-slate-800 leading-relaxed">
                    {editedBody || body}
                  </pre>
                )}
              </div>
            </div>
          </section>

          <section className="bg-white border border-slate-200 rounded-lg p-4">
            <div className="text-xs font-medium text-slate-700 mb-2">
              Negotiation Strategy
            </div>
            <div className="border-l-4 border-violet-500 bg-violet-50/50 px-3 py-2 text-xs text-slate-700 leading-relaxed whitespace-pre-wrap">
              {_highlightComparison(decisionState.negotiation_strategy ?? "")}
            </div>
          </section>

          <section className="flex flex-wrap gap-3 items-center">
            <button
              disabled={!!actionInFlight || approvalStatus !== "pending"}
              onClick={() => handle("approve")}
              className={`px-5 py-2.5 rounded-md text-sm font-semibold text-white shadow-sm transition-colors ${
                actionInFlight || approvalStatus !== "pending"
                  ? "bg-green-300 cursor-not-allowed"
                  : "bg-green-600 hover:bg-green-700"
              }`}
            >
              {actionInFlight === "approve" ? "Booking…" : "Approve"}
            </button>
            <button
              disabled={!!actionInFlight}
              onClick={() => setEditingBody((v) => !v)}
              className="px-3 py-2 rounded-md text-sm font-medium border border-slate-300 text-slate-700 hover:bg-slate-50 transition-colors"
            >
              {editingBody ? "Done editing" : "Edit"}
            </button>
            <button
              disabled={!!actionInFlight || approvalStatus !== "pending"}
              onClick={() => handle("reject")}
              className={`px-3 py-2 rounded-md text-sm font-medium border transition-colors ${
                actionInFlight || approvalStatus !== "pending"
                  ? "border-slate-200 text-slate-400 cursor-not-allowed"
                  : "border-slate-300 text-slate-700 hover:bg-slate-50"
              }`}
            >
              {actionInFlight === "reject" ? "Rejecting…" : "Reject"}
            </button>
            {editingBody && (
              <span className="text-[11px] text-slate-500">
                Edits are local — Approve still books the actual load.
              </span>
            )}
          </section>
        </>
      )}

      <section className="bg-white border border-slate-200 rounded-lg">
        <button
          onClick={() => setOverrideOpen((v) => !v)}
          className="w-full px-4 py-2 text-left text-sm font-medium text-slate-700 hover:bg-slate-50 flex items-center justify-between"
        >
          <span>Override with a different load</span>
          <span className="text-slate-400">{overrideOpen ? "▾" : "▸"}</span>
        </button>
        {overrideOpen && (
          <div className="px-4 py-3 border-t border-slate-200 space-y-3 text-sm">
            <div>
              <label className="block text-xs font-medium text-slate-600 mb-1">
                Pick a scored load
              </label>
              <select
                value={overrideLoadId}
                onChange={(e) => setOverrideLoadId(e.target.value)}
                className="w-full rounded border border-slate-300 px-3 py-2 text-sm"
              >
                <option value="">Select a load…</option>
                {scoredLoads.map((s) => (
                  <option key={s.load_board_id} value={s.load_board_id}>
                    LB{s.load_board_id} — {s.load?.origin_city} →{" "}
                    {s.load?.dest_city} • {fmtRate(s.load?.rate)} • Score{" "}
                    {Math.round(s.scoring?.final_score ?? 0)}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="block text-xs font-medium text-slate-600 mb-1">
                Reason
              </label>
              <textarea
                rows={2}
                value={overrideReason}
                onChange={(e) => setOverrideReason(e.target.value)}
                placeholder="e.g., Customer requested earlier delivery; preferred broker"
                className="w-full rounded border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <button
              disabled={!overrideLoadId || !overrideReason || !!actionInFlight}
              onClick={() =>
                handle("override", {
                  load_board_id: Number(overrideLoadId),
                  reason: overrideReason,
                })
              }
              className={`px-4 py-2 rounded text-sm font-semibold text-white ${
                !overrideLoadId || !overrideReason || actionInFlight
                  ? "bg-orange-300 cursor-not-allowed"
                  : "bg-orange-600 hover:bg-orange-700"
              }`}
            >
              {actionInFlight === "override" ? "Booking…" : "Override & Book"}
            </button>
          </div>
        )}
      </section>

      {decisionState.override_details && (
        <div className="bg-orange-50 border border-orange-200 rounded-lg p-3 text-xs text-orange-900">
          <span className="font-semibold">Dispatcher override.</span>{" "}
          {decisionState.override_details.reason ??
            "Dispatcher chose a different load."}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Trace Log (Step 7)
//
// Filter bar: component (server-side, /trace-log?component=) + event_type
// (client-side, Gap 2). Timeline cards with badges + expandable details.
// Summary stats include "Guardrail checks: N" derived from the rows.
// Schedule Monitor traces (disruption_id IS NULL) are intentionally absent.
// ---------------------------------------------------------------------------

const COMPONENT_OPTIONS = [
  { value: "", label: "All components" },
  { value: "engine", label: "Engine" },
  { value: "supervisor", label: "Supervisor" },
  { value: "replanning", label: "Replanning" },
  { value: "load_scout", label: "Load Scout" },
  { value: "market_intel", label: "Market Intel" },
  { value: "broker_outreach", label: "Broker Outreach" },
  { value: "schedule_monitor", label: "Schedule Monitor" },
  { value: "guardrail", label: "Guardrail" },
];

const EVENT_TYPE_OPTIONS = [
  "",
  "started",
  "completed",
  "blocked",
  "warning",
  "error",
  "decision",
  "approval",
];

const COMPONENT_BADGE = {
  engine: "bg-blue-100 text-blue-800",
  supervisor: "bg-slate-200 text-slate-800",
  replanning: "bg-violet-100 text-violet-800",
  load_scout: "bg-violet-100 text-violet-800",
  market_intel: "bg-violet-100 text-violet-800",
  broker_outreach: "bg-violet-100 text-violet-800",
  schedule_monitor: "bg-violet-100 text-violet-800",
  guardrail: "bg-orange-100 text-orange-800",
};

const EVENT_BADGE = {
  started: "bg-slate-100 text-slate-700",
  completed: "bg-green-100 text-green-800",
  blocked: "bg-red-100 text-red-800",
  warning: "bg-yellow-100 text-yellow-800",
  error: "bg-red-100 text-red-800",
  decision: "bg-violet-100 text-violet-800",
  approval: "bg-yellow-100 text-yellow-800",
};

function TraceCard({ row }) {
  const [open, setOpen] = useState(false);
  let parsed = null;
  if (row.details_json) {
    try {
      parsed = JSON.parse(row.details_json);
    } catch {
      parsed = null;
    }
  }
  return (
    <div className="bg-white border border-slate-200 rounded-lg p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2 flex-wrap min-w-0">
          <span className="text-[11px] tabular-nums text-slate-500">
            {fmtTraceTime(row.timestamp)}
          </span>
          <span
            className={`text-[10px] uppercase tracking-wide px-2 py-0.5 rounded ${COMPONENT_BADGE[row.component] ?? "bg-slate-100 text-slate-700"}`}
          >
            {row.component}
          </span>
          <span
            className={`text-[10px] uppercase tracking-wide px-2 py-0.5 rounded ${EVENT_BADGE[row.event_type] ?? "bg-slate-100 text-slate-700"}`}
          >
            {row.event_type}
          </span>
          <span className="text-xs text-slate-700 truncate">{row.message}</span>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {row.duration_ms != null && (
            <span className="text-[11px] tabular-nums text-slate-500">
              {row.duration_ms} ms
            </span>
          )}
          {parsed != null && (
            <button
              onClick={() => setOpen((v) => !v)}
              className="inline-flex items-center gap-1 text-[11px] text-slate-500 hover:text-slate-900"
              aria-expanded={open}
            >
              {open ? "Hide" : "Details"}
              <span
                className={`inline-block transition-transform duration-150 ${open ? "rotate-90" : ""}`}
                aria-hidden="true"
              >
                ▸
              </span>
            </button>
          )}
        </div>
      </div>
      {open && parsed != null && (
        <pre className="mt-2 bg-slate-900 text-slate-100 text-[11px] rounded p-2 overflow-x-auto max-h-72">
          {JSON.stringify(parsed, null, 2)}
        </pre>
      )}
    </div>
  );
}

function TraceLogScreen({ disruptionId, banners }) {
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(false);
  const [component, setComponent] = useState("");
  const [eventType, setEventType] = useState("");
  const [orderDesc, setOrderDesc] = useState(true);

  const fetchRows = useCallback(async () => {
    if (!disruptionId) {
      setRows([]);
      return;
    }
    setLoading(true);
    try {
      const params = new URLSearchParams();
      params.set("disruption_id", String(disruptionId));
      if (component) params.set("component", component);
      const { items } = await api(`/api/v1/trace-log?${params}`);
      setRows(items);
    } catch (e) {
      banners?.error?.(`Could not load traces: ${e.message ?? e}`);
      setRows([]);
    } finally {
      setLoading(false);
    }
  }, [disruptionId, component, banners]);

  useEffect(() => {
    fetchRows();
  }, [fetchRows]);

  const filtered = useMemo(() => {
    let r = rows;
    if (eventType) r = r.filter((x) => x.event_type === eventType);
    return [...r].sort((a, b) => {
      const ta = new Date(a.timestamp).getTime();
      const tb = new Date(b.timestamp).getTime();
      return orderDesc ? tb - ta : ta - tb;
    });
  }, [rows, eventType, orderDesc]);

  // Summary stats (spec lines 318-325).
  const stats = useMemo(() => {
    const total = rows.length;
    const ts = rows
      .map((r) => new Date(r.timestamp).getTime())
      .filter((n) => !isNaN(n));
    const first = ts.length ? Math.min(...ts) : null;
    const last = ts.length ? Math.max(...ts) : null;
    const durMs = first != null && last != null ? last - first : null;
    // Pull "scanned/blocked/scored" from the load_scout completed message.
    const lsCompleted = rows.find(
      (r) => r.component === "load_scout" && r.event_type === "completed",
    );
    let scanned = "—",
      blocked = "—",
      scored = "—";
    if (lsCompleted) {
      const m = lsCompleted.message.match(
        /(\d+)\s*scanned[^\d]+(\d+)\s*blocked[^\d]+(\d+)\s*scored/i,
      );
      if (m) {
        scanned = m[1];
        blocked = m[2];
        scored = m[3];
      }
    }
    const guardrailChecks = rows.filter(
      (r) =>
        r.component === "guardrail" &&
        ["completed", "warning", "blocked"].includes(r.event_type),
    ).length;
    return { total, durMs, scanned, blocked, scored, guardrailChecks };
  }, [rows]);

  if (!disruptionId) {
    return (
      <div className="p-8 text-sm text-slate-500 max-w-3xl mx-auto">
        Trace Log shows the observability trail for the active disruption.
        Trigger a disruption (or pick a recent one) to see the timeline here.
      </div>
    );
  }

  return (
    <div className="p-6 space-y-4 max-w-7xl mx-auto">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-lg font-semibold text-slate-800">
          Trace Log — Disruption #{disruptionId}
        </h2>
        <div className="text-[11px] text-slate-500">
          Schedule Monitor scans run with disruption_id = NULL and are
          intentionally excluded.
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-[1fr_280px] gap-4">
        <div className="space-y-3">
          <div className="flex flex-wrap gap-2 items-end bg-white border border-slate-200 rounded-lg p-3">
            <div>
              <label className="block text-[10px] uppercase tracking-wider text-slate-500">
                Component (server filter)
              </label>
              <select
                value={component}
                onChange={(e) => setComponent(e.target.value)}
                className="rounded border border-slate-300 px-3 py-1.5 text-sm"
              >
                {COMPONENT_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="block text-[10px] uppercase tracking-wider text-slate-500">
                Event type (client filter)
              </label>
              <select
                value={eventType}
                onChange={(e) => setEventType(e.target.value)}
                className="rounded border border-slate-300 px-3 py-1.5 text-sm capitalize"
              >
                {EVENT_TYPE_OPTIONS.map((o) => (
                  <option key={o} value={o}>
                    {o ? o : "All event types"}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex-1" />
            <button
              onClick={() => setOrderDesc((v) => !v)}
              className="text-xs px-3 py-1.5 rounded border border-slate-300 hover:bg-slate-50"
            >
              {orderDesc ? "Newest first" : "Oldest first"}
            </button>
            <button
              onClick={fetchRows}
              disabled={loading}
              className="text-xs px-3 py-1.5 rounded border border-slate-300 hover:bg-slate-50"
            >
              {loading ? "Refreshing…" : "Refresh"}
            </button>
          </div>

          {loading ? (
            <div className="text-xs text-slate-500 italic">Loading traces…</div>
          ) : filtered.length === 0 ? (
            <div className="text-xs text-slate-500 italic">
              No trace events for this filter combination.
            </div>
          ) : (
            <div className="space-y-2">
              {filtered.map((r) => (
                <TraceCard key={r.id} row={r} />
              ))}
            </div>
          )}
        </div>

        <div className="space-y-3">
          <div className="bg-white border border-slate-200 rounded-lg p-3 text-sm">
            <div className="text-[10px] uppercase tracking-wider text-slate-500">
              Summary
            </div>
            <ul className="mt-1 text-xs space-y-0.5 text-slate-700">
              <li>Total events: {stats.total}</li>
              <li>
                Full duration:{" "}
                {stats.durMs != null
                  ? `${(stats.durMs / 1000).toFixed(2)}s`
                  : "—"}
              </li>
              <li>Loads scanned: {stats.scanned}</li>
              <li>Loads blocked: {stats.blocked}</li>
              <li>Loads scored: {stats.scored}</li>
              <li>Guardrail checks: {stats.guardrailChecks} (across all loads)</li>
            </ul>
          </div>
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Evaluations (Step 8)
//
// Three sub-sections: scenario suite (synchronous, 4-12s), decision quality
// (distribution + trend + system_health_score), override analysis (pattern
// cards with conditional Apply Recommended Weights button).
// ---------------------------------------------------------------------------

const GRADE_COLORS = {
  A: "bg-green-500",
  B: "bg-emerald-500",
  C: "bg-yellow-500",
  D: "bg-orange-500",
  F: "bg-red-500",
};

const GRADE_LABEL_TEXT = {
  A: "text-green-700",
  B: "text-emerald-700",
  C: "text-yellow-700",
  D: "text-orange-700",
  F: "text-red-700",
};

const TREND_BADGE = {
  improving: { label: "Improving", className: "bg-green-100 text-green-800" },
  stable: { label: "Stable", className: "bg-slate-200 text-slate-700" },
  degrading: { label: "Degrading", className: "bg-red-100 text-red-800" },
  insufficient_data: {
    label: "Insufficient data",
    className: "bg-slate-200 text-slate-600",
  },
};

const CONFIDENCE_BADGE = {
  low: { label: "Low", className: "bg-slate-200 text-slate-700" },
  medium: { label: "Medium", className: "bg-yellow-100 text-yellow-800" },
  high: { label: "High", className: "bg-green-100 text-green-800" },
};

const PATTERN_DESCRIPTIONS = {
  earlier_delivery: "Dispatcher prefers earlier delivery times",
  less_deadhead: "Dispatcher prefers loads with less deadhead",
  higher_rate_per_mile: "Dispatcher prefers loads with higher $/mi",
};

function ScenarioSuite({ banners }) {
  const [running, setRunning] = useState(false);
  const [data, setData] = useState(null);
  const [expanded, setExpanded] = useState(new Set());

  const run = async () => {
    setRunning(true);
    setData(null);
    try {
      const result = await api("/api/v1/evals/run-scenarios");
      setData(result);
      banners.success(
        `${result.passed}/${result.total} scenarios passed (${(result.execution_time_ms / 1000).toFixed(1)}s).`,
      );
    } catch (e) {
      banners.error(`Scenario run failed: ${e.message ?? e}`);
    } finally {
      setRunning(false);
    }
  };

  const toggle = (i) => {
    const next = new Set(expanded);
    if (next.has(i)) next.delete(i);
    else next.add(i);
    setExpanded(next);
  };

  return (
    <section className="bg-white border border-slate-200 rounded-lg p-5 space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-slate-800">Scenario Suite</h3>
        <button
          onClick={run}
          disabled={running}
          className={`px-3 py-1.5 rounded text-xs font-semibold text-white ${
            running ? "bg-slate-400" : "bg-slate-900 hover:bg-slate-800"
          }`}
        >
          {running ? "Running 8 scenarios..." : "Run All Scenarios"}
        </button>
      </div>
      {running && (
        <div className="text-xs text-slate-500 italic">
          Running scenarios... this resets the database 8 times so it usually
          takes 12-25 seconds.
        </div>
      )}
      {data && (
        <>
          <div
            className={`text-sm font-semibold ${
              data.failed === 0 ? "text-green-700" : "text-red-700"
            }`}
          >
            {data.passed}/{data.total} {data.failed === 0 ? "passed" : "failed"}
            <span className="text-xs text-slate-500 font-normal">
              {" "}
              · {(data.execution_time_ms / 1000).toFixed(1)}s
            </span>
          </div>
          <table className="min-w-full text-xs">
            <thead className="text-[10px] uppercase tracking-wider text-slate-500">
              <tr>
                <th className="text-left py-1 pr-3 w-8">#</th>
                <th className="text-left py-1 pr-3">Scenario</th>
                <th className="text-left py-1 pr-3 w-20">Result</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {data.results.map((r, idx) => (
                <React.Fragment key={r.name}>
                  <tr
                    className="border-t border-slate-100 cursor-pointer hover:bg-slate-50"
                    onClick={() => toggle(idx)}
                  >
                    <td className="py-1.5 pr-3 tabular-nums">{idx + 1}</td>
                    <td className="py-1.5 pr-3">{r.name}</td>
                    <td className="py-1.5 pr-3">
                      <span
                        className={`inline-flex items-center gap-1 text-[10px] uppercase tracking-wide px-2 py-0.5 rounded ${
                          r.passed
                            ? "bg-green-100 text-green-800"
                            : "bg-red-100 text-red-800"
                        }`}
                      >
                        <span aria-hidden="true">{r.passed ? "✓" : "✗"}</span>
                        {r.passed ? "Passed" : "Failed"}
                      </span>
                    </td>
                    <td className="py-1.5 text-right text-slate-400">
                      {expanded.has(idx) ? "▾" : "▸"}
                    </td>
                  </tr>
                  {expanded.has(idx) && (
                    <tr className="border-t border-slate-100 bg-slate-50">
                      <td colSpan={4} className="py-2 px-3 text-xs">
                        <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                          <div>
                            <div className="font-semibold text-slate-700">
                              Expected
                            </div>
                            <div className="text-slate-600 whitespace-pre-wrap">
                              {r.expected}
                            </div>
                          </div>
                          <div>
                            <div className="font-semibold text-slate-700">
                              Actual
                            </div>
                            <div className="text-slate-600 whitespace-pre-wrap">
                              {r.actual}
                            </div>
                          </div>
                          <div className="lg:col-span-2">
                            <div className="font-semibold text-slate-700">
                              Explanation
                            </div>
                            <div className="text-slate-600 whitespace-pre-wrap">
                              {r.explanation}
                            </div>
                            {r.error && (
                              <div className="mt-1 text-red-600">
                                Error: {r.error}
                              </div>
                            )}
                          </div>
                        </div>
                      </td>
                    </tr>
                  )}
                </React.Fragment>
              ))}
            </tbody>
          </table>
        </>
      )}
      {!data && !running && (
        <div className="text-xs text-slate-500 italic">
          Click Run All Scenarios to execute the 8 Phase 4 scenario tests
          end-to-end against a fresh demo DB.
        </div>
      )}
    </section>
  );
}

function DecisionQualitySection() {
  const [quality, setQuality] = useState(null);
  const [summary, setSummary] = useState(null);
  const [recent, setRecent] = useState([]);
  const [error, setError] = useState(null);

  const refresh = useCallback(async () => {
    try {
      const [q, s, r] = await Promise.all([
        api("/api/v1/evals/decision-quality"),
        api("/api/v1/evals/summary"),
        api("/api/v1/decisions?limit=10"),
      ]);
      setQuality(q);
      setSummary(s);
      setRecent(r.items ?? []);
      setError(null);
    } catch (e) {
      setError(e.message ?? String(e));
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  if (error) {
    return (
      <section className="bg-white border border-slate-200 rounded-lg p-5">
        <div className="text-sm text-red-600">{error}</div>
      </section>
    );
  }
  if (!quality) {
    return (
      <section className="bg-white border border-slate-200 rounded-lg p-5">
        <div className="text-xs text-slate-500">Loading decision quality…</div>
      </section>
    );
  }

  const counts = quality.counts ?? {};
  const total = quality.total_graded ?? 0;

  const trendCfg =
    TREND_BADGE[quality.trend] ?? {
      label: quality.trend ?? "—",
      className: "bg-slate-200 text-slate-700",
    };

  return (
    <section className="bg-white border border-slate-200 rounded-lg p-5 space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-slate-800">
          Decision Quality
        </h3>
        <button
          onClick={refresh}
          className="text-xs px-3 py-1 rounded border border-slate-300 hover:bg-slate-50"
        >
          Refresh
        </button>
      </div>

      {total === 0 ? (
        <div className="text-xs text-slate-500 italic">
          No graded decisions yet. Approve, reject, or override a few
          recommendations to see the distribution here.
        </div>
      ) : (
        <>
          <div>
            <div className="text-[11px] uppercase tracking-wider text-slate-500 mb-1">
              Distribution ({total} graded)
            </div>
            <div className="flex h-3 rounded overflow-hidden border border-slate-200">
              {["A", "B", "C", "D", "F"].map((g) => {
                const pct = total ? ((counts[g] ?? 0) / total) * 100 : 0;
                if (!pct) return null;
                return (
                  <div
                    key={g}
                    className={GRADE_COLORS[g]}
                    style={{ width: `${pct}%` }}
                    title={`${g}: ${counts[g]} (${pct.toFixed(1)}%)`}
                  />
                );
              })}
            </div>
            <div className="mt-1 grid grid-cols-5 gap-2 text-[11px]">
              {["A", "B", "C", "D", "F"].map((g) => (
                <div key={g} className="text-center">
                  <div className={`font-semibold ${GRADE_LABEL_TEXT[g]}`}>
                    {g}
                  </div>
                  <div className="text-slate-600">{counts[g] ?? 0}</div>
                </div>
              ))}
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 text-sm">
            <div>
              <div className="text-[11px] uppercase tracking-wider text-slate-500">
                Average grade
              </div>
              <div
                className={`text-2xl font-semibold ${GRADE_LABEL_TEXT[quality.average_grade] ?? "text-slate-700"}`}
              >
                {quality.average_grade ?? "—"}
              </div>
            </div>
            <div>
              <div className="text-[11px] uppercase tracking-wider text-slate-500">
                Trend
              </div>
              <span
                className={`inline-block mt-1 text-xs px-2 py-1 rounded font-medium ${trendCfg.className}`}
              >
                {trendCfg.label}
              </span>
            </div>
            {summary && (
              <div>
                <div className="text-[11px] uppercase tracking-wider text-slate-500">
                  System health
                </div>
                <div className="text-2xl font-semibold tabular-nums text-slate-800">
                  {summary.system_health_score ?? 0}%
                </div>
                <div className="text-[11px] text-slate-500">
                  Overall system quality: {summary.system_health_score ?? 0}%
                  optimal (A+B share)
                </div>
              </div>
            )}
          </div>
        </>
      )}

      <div>
        <div className="text-[11px] uppercase tracking-wider text-slate-500 mb-1">
          Recent decisions
        </div>
        {recent.length === 0 ? (
          <div className="text-xs text-slate-500 italic">
            No decisions logged yet.
          </div>
        ) : (
          <table className="min-w-full text-xs">
            <thead className="text-[10px] uppercase tracking-wider text-slate-500">
              <tr>
                <th className="text-left py-1 pr-3">When</th>
                <th className="text-left py-1 pr-3">Disruption</th>
                <th className="text-left py-1 pr-3">Agent</th>
                <th className="text-left py-1 pr-3">Recommended</th>
                <th className="text-left py-1 pr-3">Action</th>
                <th className="text-left py-1">Grade</th>
              </tr>
            </thead>
            <tbody>
              {recent.map((r) => (
                <tr key={r.id} className="border-t border-slate-100">
                  <td className="py-1.5 pr-3 text-slate-700">
                    {fmtDateTime(r.created_at)}
                  </td>
                  <td className="py-1.5 pr-3">
                    #{r.disruption_id} ·{" "}
                    {String(r.disruption_type ?? "").replace(/_/g, " ")}
                  </td>
                  <td className="py-1.5 pr-3">{r.agent_name}</td>
                  <td className="py-1.5 pr-3 tabular-nums">
                    {r.recommended_load_id != null
                      ? `LB${r.recommended_load_id}`
                      : "—"}
                    {r.override_load_id != null && (
                      <span className="text-orange-600">
                        {" "}
                        → LB{r.override_load_id}
                      </span>
                    )}
                  </td>
                  <td className="py-1.5 pr-3 capitalize">
                    {r.dispatcher_action}
                  </td>
                  <td className="py-1.5">
                    <span
                      className={`inline-block px-1.5 py-0.5 text-[10px] font-semibold rounded ${
                        ["A", "B", "C", "D", "F"].includes(r.quality_grade)
                          ? `${GRADE_LABEL_TEXT[r.quality_grade]} bg-slate-100`
                          : "bg-slate-100 text-slate-500"
                      }`}
                    >
                      {r.quality_grade ?? "—"}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </section>
  );
}

function OverrideAnalysisSection({ banners, refreshSettings, carrierSettings }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [applying, setApplying] = useState(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const result = await api("/api/v1/evals/override-analysis");
      setData(result);
    } catch (e) {
      banners.error(`Could not load override analysis: ${e.message ?? e}`);
    } finally {
      setLoading(false);
    }
  }, [banners]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const recommendationsByPattern = useMemo(() => {
    const m = new Map();
    for (const r of data?.weight_adjustment_recommendations ?? []) {
      m.set(r.pattern, r);
    }
    return m;
  }, [data]);

  const apply = async (rec) => {
    setApplying(rec.weight_name);
    try {
      await api("/api/v1/carrier-settings", {
        method: "PATCH",
        body: { [rec.weight_name]: rec.proposed_value },
      });
      await refreshSettings();
      banners.success(
        `${rec.weight_name} updated: ${rec.current_value} → ${rec.proposed_value}.`,
      );
      refresh();
    } catch (e) {
      banners.error(`Apply failed: ${e.message ?? e}`);
    } finally {
      setApplying(null);
    }
  };

  if (loading && !data) {
    return (
      <section className="bg-white border border-slate-200 rounded-lg p-5">
        <div className="text-xs text-slate-500">
          Loading override analysis…
        </div>
      </section>
    );
  }
  if (!data) return null;

  const totalDecisions = data.total_decisions ?? 0;
  const totalOverrides = data.total_overrides ?? 0;
  const overrideRate = data.override_rate ?? 0;
  const confidenceCfg =
    CONFIDENCE_BADGE[data.confidence] ?? {
      label: data.confidence ?? "—",
      className: "bg-slate-200 text-slate-700",
    };

  return (
    <section className="bg-white border border-slate-200 rounded-lg p-5 space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-slate-800">
          Override Analysis (Learning Loop)
        </h3>
        <button
          onClick={refresh}
          className="text-xs px-3 py-1 rounded border border-slate-300 hover:bg-slate-50"
        >
          Refresh
        </button>
      </div>

      <div className="flex items-center gap-3 flex-wrap text-xs text-slate-700">
        <span className="font-semibold">
          Override rate:{" "}
          <span className="tabular-nums">
            {totalOverrides}/{totalDecisions} ={" "}
            {(overrideRate * 100).toFixed(1)}%
          </span>
        </span>
        <span
          className={`text-[10px] uppercase tracking-wide px-2 py-0.5 rounded ${confidenceCfg.className}`}
        >
          Confidence: {confidenceCfg.label}
        </span>
      </div>

      {data.patterns.length === 0 ? (
        <div className="text-xs text-slate-500 italic">
          No override patterns detected yet — override at least 2 decisions to
          unlock weight recommendations.
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
          {data.patterns.map((p) => {
            const rec = recommendationsByPattern.get(p.pattern);
            const description =
              PATTERN_DESCRIPTIONS[p.pattern] ??
              (p.pattern.startsWith("market_specific:")
                ? `Dispatcher overrides cluster around ${p.pattern.split(":")[1]}`
                : p.pattern);
            const ratioText = `In ${p.count} out of ${totalOverrides} overrides${rec ? `, the dispatcher chose a load with ${PATTERN_DESCRIPTIONS[p.pattern]?.replace(/^Dispatcher prefers /, "") ?? "this property"}` : ""}.`;
            return (
              <div
                key={p.pattern}
                className="border border-slate-200 rounded-lg p-3 space-y-2 bg-slate-50/40"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="text-sm font-semibold text-slate-800">
                    {description}
                  </div>
                  <span
                    className={`text-[10px] uppercase tracking-wide px-2 py-0.5 rounded ${confidenceCfg.className}`}
                  >
                    {confidenceCfg.label}
                  </span>
                </div>
                <div className="text-xs text-slate-600">{ratioText}</div>
                {rec && (
                  <>
                    <div className="text-xs text-slate-700 italic">
                      {rec.message}
                    </div>
                    <div className="text-xs text-slate-700 tabular-nums">
                      <span className="font-mono px-1 bg-slate-100 rounded">
                        {rec.weight_name}
                      </span>{" "}
                      <span className="text-slate-500">
                        {rec.current_value.toFixed(2)} →{" "}
                      </span>
                      <span className="text-green-700 font-semibold">
                        {rec.proposed_value.toFixed(2)}
                      </span>
                    </div>
                    <button
                      onClick={() => apply(rec)}
                      disabled={!!applying}
                      className={`text-xs font-semibold px-3 py-1 rounded text-white ${
                        applying === rec.weight_name
                          ? "bg-slate-400 cursor-not-allowed"
                          : "bg-violet-600 hover:bg-violet-700"
                      }`}
                    >
                      {applying === rec.weight_name
                        ? "Applying…"
                        : "Apply Recommended Weights"}
                    </button>
                  </>
                )}
                {!rec && (
                  <div className="text-[11px] text-slate-500 italic">
                    Pattern detected but no weight adjustment is mapped — this
                    is a market-specific pattern; override more decisions to
                    accumulate weight recommendations.
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

function EvalsScreen({ banners, refreshSettings, carrierSettings }) {
  return (
    <div className="p-6 space-y-5 max-w-7xl mx-auto">
      <h2 className="text-lg font-semibold text-slate-800">Evaluations</h2>
      <ScenarioSuite banners={banners} />
      <DecisionQualitySection />
      <OverrideAnalysisSection
        banners={banners}
        refreshSettings={refreshSettings}
        carrierSettings={carrierSettings}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Settings (Step 9)
//
// Five grouped sections: Company, Operating Costs, Optimization Weights
// (sliders 0..1), Thresholds, Driver Policies. Dirty-field highlighting,
// Save (PATCH only the dirty subset), Reset to Defaults (frontend constant).
// ---------------------------------------------------------------------------

const SETTINGS_DEFAULTS = {
  cost_per_mile: 1.65,
  deadhead_cost_multiplier: 1.0,
  dwell_cost_per_hour: 60,
  fuel_cost_per_gallon: 3.8,
  avg_mpg: 6.5,
  market_capacity_weight: 0.15,
  deadhead_penalty_weight: 0.25,
  mile_fairness_weight: 0.1,
  time_of_day_weight: 0.1,
  minimum_rate_per_mile: 2.2,
  profitability_floor_score: 40,
  rate_sanity_threshold_pct: 30,
  target_weekly_miles: 2500,
  hos_buffer_hours: 1.0,
  rest_buffer_hours: 2.0,
  home_time_priority: "medium",
};

const SECTION_FIELDS = {
  company: [
    { key: "company_name", label: "Company name", type: "text" },
    { key: "mc_number", label: "MC number", type: "text" },
    { key: "dot_number", label: "DOT number", type: "text" },
  ],
  costs: [
    { key: "cost_per_mile", label: "Cost per mile ($)", type: "number", step: 0.01 },
    {
      key: "deadhead_cost_multiplier",
      label: "Deadhead cost multiplier",
      type: "number",
      step: 0.05,
    },
    { key: "dwell_cost_per_hour", label: "Dwell cost / hour ($)", type: "number", step: 1 },
    {
      key: "fuel_cost_per_gallon",
      label: "Fuel cost / gallon ($)",
      type: "number",
      step: 0.01,
    },
    { key: "avg_mpg", label: "Avg MPG", type: "number", step: 0.1 },
  ],
  weights: [
    { key: "market_capacity_weight", label: "Market capacity weight" },
    { key: "deadhead_penalty_weight", label: "Deadhead penalty weight" },
    { key: "mile_fairness_weight", label: "Mile fairness weight" },
    { key: "time_of_day_weight", label: "Time-of-day weight" },
  ],
  thresholds: [
    {
      key: "minimum_rate_per_mile",
      label: "Minimum rate per mile ($)",
      type: "number",
      step: 0.05,
    },
    {
      key: "profitability_floor_score",
      label: "Profitability floor score",
      type: "number",
      step: 1,
    },
    {
      key: "rate_sanity_threshold_pct",
      label: "Rate sanity threshold (%)",
      type: "number",
      step: 1,
    },
    {
      key: "target_weekly_miles",
      label: "Target weekly miles",
      type: "number",
      step: 50,
    },
  ],
  policies: [
    { key: "hos_buffer_hours", label: "HOS buffer (hours)", type: "number", step: 0.25 },
    { key: "rest_buffer_hours", label: "Rest buffer (hours)", type: "number", step: 0.25 },
    {
      key: "home_time_priority",
      label: "Home time priority",
      type: "select",
      options: ["high", "medium", "low"],
    },
  ],
};

function SettingsField({ field, value, original, onChange, dirty, disabled }) {
  const cell = `block w-full rounded border border-slate-300 px-3 py-1.5 text-sm ${dirty ? "bg-yellow-50" : "bg-white"}`;
  if (field.type === "select") {
    return (
      <select
        value={value}
        onChange={(e) => onChange(field.key, e.target.value)}
        className={cell}
        disabled={disabled}
      >
        {field.options.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </select>
    );
  }
  if (field.type === "number") {
    return (
      <input
        type="number"
        value={value ?? ""}
        step={field.step ?? 1}
        onChange={(e) => onChange(field.key, e.target.value === "" ? "" : Number(e.target.value))}
        className={cell}
        disabled={disabled}
      />
    );
  }
  return (
    <input
      type="text"
      value={value ?? ""}
      onChange={(e) => onChange(field.key, e.target.value)}
      className={cell}
      disabled={disabled}
    />
  );
}

function _equipmentTypesList(value) {
  if (!value) return [];
  if (Array.isArray(value)) return value;
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (trimmed.startsWith("[")) {
      try {
        return JSON.parse(trimmed);
      } catch {
        return [];
      }
    }
    return trimmed
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }
  return [];
}

function SettingsScreen({
  carrierSettings,
  refreshSettings,
  banners,
  setUnsavedSettings,
}) {
  const [draft, setDraft] = useState(carrierSettings ?? {});
  const [saving, setSaving] = useState(false);

  // Reset draft to canonical settings whenever they refresh from the server.
  useEffect(() => {
    setDraft(carrierSettings ?? {});
  }, [carrierSettings]);

  const dirtyKeys = useMemo(() => {
    const out = new Set();
    for (const k of Object.keys(draft ?? {})) {
      const a = draft[k];
      const b = (carrierSettings ?? {})[k];
      if (a !== b) out.add(k);
    }
    return out;
  }, [draft, carrierSettings]);

  // Surface dirty state to the App so tab-switch can prompt.
  useEffect(() => {
    setUnsavedSettings(dirtyKeys.size > 0);
  }, [dirtyKeys, setUnsavedSettings]);

  const handleChange = (key, val) => {
    setDraft((d) => ({ ...d, [key]: val }));
  };

  const save = async () => {
    if (dirtyKeys.size === 0) return;
    const body = {};
    for (const k of dirtyKeys) body[k] = draft[k];
    setSaving(true);
    try {
      await api("/api/v1/carrier-settings", { method: "PATCH", body });
      await refreshSettings();
      setUnsavedSettings(false);
      banners.success(
        "Settings saved. Changes take effect on the next optimization run.",
      );
    } catch (e) {
      banners.error(`Save failed: ${e.message ?? e}`);
    } finally {
      setSaving(false);
    }
  };

  const resetDefaults = async () => {
    const ok = window.confirm(
      "Reset every setting to the demo defaults? Current values will be discarded.",
    );
    if (!ok) return;
    const body = { ...SETTINGS_DEFAULTS };
    setSaving(true);
    try {
      await api("/api/v1/carrier-settings", { method: "PATCH", body });
      await refreshSettings();
      setUnsavedSettings(false);
      banners.success("Settings restored to demo defaults.");
    } catch (e) {
      banners.error(`Reset failed: ${e.message ?? e}`);
    } finally {
      setSaving(false);
    }
  };

  const equipmentTypes = _equipmentTypesList(carrierSettings?.equipment_types);

  return (
    <div className="p-6 max-w-4xl mx-auto space-y-5">
      {dirtyKeys.size > 0 && (
        <div className="bg-yellow-50 border border-yellow-300 rounded-lg p-3 text-xs text-yellow-900">
          You have unsaved changes ({dirtyKeys.size} field
          {dirtyKeys.size === 1 ? "" : "s"}).
        </div>
      )}

      <div className="flex items-center justify-between">
        <h2 className="text-lg font-semibold text-slate-800">Settings</h2>
        <div className="flex items-center gap-2">
          <button
            onClick={resetDefaults}
            disabled={saving}
            className="text-xs px-3 py-1.5 rounded border border-slate-300 hover:bg-slate-50 disabled:opacity-50"
          >
            Reset to Defaults
          </button>
          <button
            onClick={save}
            disabled={saving || dirtyKeys.size === 0}
            className={`text-xs font-semibold px-3 py-1.5 rounded text-white ${
              saving || dirtyKeys.size === 0
                ? "bg-slate-400 cursor-not-allowed"
                : "bg-slate-900 hover:bg-slate-800"
            }`}
          >
            {saving ? "Saving..." : "Save Settings"}
          </button>
        </div>
      </div>

      <SettingsCard title="Company">
        {SECTION_FIELDS.company.map((field) => (
          <SettingsRow
            key={field.key}
            field={field}
            draft={draft}
            original={carrierSettings}
            onChange={handleChange}
            dirty={dirtyKeys.has(field.key)}
            disabled={saving}
          />
        ))}
        <div className="grid grid-cols-1 sm:grid-cols-[180px_1fr] gap-x-4 gap-y-1 items-center">
          <div className="text-xs text-slate-600">Equipment types</div>
          <div className="flex flex-wrap gap-1">
            {equipmentTypes.length === 0 ? (
              <span className="text-xs text-slate-500 italic">—</span>
            ) : (
              equipmentTypes.map((e) => (
                <span
                  key={e}
                  className="text-[11px] uppercase tracking-wide bg-slate-100 text-slate-700 px-2 py-0.5 rounded"
                >
                  {e}
                </span>
              ))
            )}
          </div>
        </div>
      </SettingsCard>

      <SettingsCard title="Operating Costs">
        {SECTION_FIELDS.costs.map((field) => (
          <SettingsRow
            key={field.key}
            field={field}
            draft={draft}
            original={carrierSettings}
            onChange={handleChange}
            dirty={dirtyKeys.has(field.key)}
            disabled={saving}
          />
        ))}
      </SettingsCard>

      <SettingsCard title="Optimization Weights">
        {SECTION_FIELDS.weights.map((field) => {
          const v = draft?.[field.key] ?? 0;
          return (
            <div
              key={field.key}
              className={`grid grid-cols-1 sm:grid-cols-[180px_1fr_60px] gap-x-4 gap-y-1 items-center ${dirtyKeys.has(field.key) ? "bg-yellow-50 -mx-2 px-2 rounded" : ""}`}
            >
              <label className="text-xs text-slate-600">{field.label}</label>
              <input
                type="range"
                min={0}
                max={1}
                step={0.01}
                value={v}
                onChange={(e) =>
                  handleChange(field.key, Number(e.target.value))
                }
                disabled={saving}
                className="w-full accent-emerald-600"
              />
              <div className="text-xs tabular-nums text-slate-700">
                {Number(v).toFixed(2)}
              </div>
            </div>
          );
        })}
        <div className="text-[11px] text-slate-500 italic mt-1">
          Weights are normalized automatically. Higher weight = system cares
          more about this factor.
        </div>
      </SettingsCard>

      <SettingsCard title="Thresholds">
        {SECTION_FIELDS.thresholds.map((field) => (
          <SettingsRow
            key={field.key}
            field={field}
            draft={draft}
            original={carrierSettings}
            onChange={handleChange}
            dirty={dirtyKeys.has(field.key)}
            disabled={saving}
          />
        ))}
      </SettingsCard>

      <SettingsCard title="Driver Policies">
        {SECTION_FIELDS.policies.map((field) => (
          <SettingsRow
            key={field.key}
            field={field}
            draft={draft}
            original={carrierSettings}
            onChange={handleChange}
            dirty={dirtyKeys.has(field.key)}
            disabled={saving}
          />
        ))}
      </SettingsCard>
    </div>
  );
}

function SettingsCard({ title, children }) {
  return (
    <section className="bg-white border border-slate-200 rounded-lg p-4 space-y-3">
      <div className="text-sm font-semibold text-slate-700">{title}</div>
      {children}
    </section>
  );
}

function SettingsRow({ field, draft, original, onChange, dirty, disabled }) {
  return (
    <div
      className={`grid grid-cols-1 sm:grid-cols-[180px_1fr] gap-x-4 gap-y-1 items-center ${dirty ? "bg-yellow-50 -mx-2 px-2 rounded" : ""}`}
    >
      <label className="text-xs text-slate-600">{field.label}</label>
      <SettingsField
        field={field}
        value={draft?.[field.key]}
        original={original?.[field.key]}
        onChange={onChange}
        dirty={dirty}
        disabled={disabled}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Mount
// ---------------------------------------------------------------------------
const container = document.getElementById("root");
const root = ReactDOM.createRoot(container);
root.render(<App />);
