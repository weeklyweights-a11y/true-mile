# TrueMile Dispatch Intelligence Demo

> AI-powered dispatch intelligence for trucking carriers — turning every disruption into a profit-aware, constraint-safe, human-approvable plan in seconds.

## Overview

TrueMile is a working demo of a four-layer dispatch system: a CP-SAT optimization engine that re-plans the week when a disruption hits, a LangGraph-supervised agent layer that explains the plan and scouts replacement loads, five guardrails that catch the bad recommendations LLMs love to make, and an evaluation harness that grades every decision and learns from dispatcher overrides. It is built around the workflow of a single dispatcher managing eight drivers across the U.S. lower-48, and runs end-to-end on a laptop with one API key.

## Architecture

The system is wired as four layers. **Layer 1** (the optimizer) deterministically reassigns disrupted loads. **Layer 2** (LangGraph + Gemini) wraps that with explainable agent reasoning. Five guardrails sit at three different boundaries: G1, G3, and G5 run *inside* Load Scout to filter loads before scoring; G2 runs as a *post-scoring* node between Scout and Broker Outreach; G4 runs at the *supervisor* level on the engine's reassignments. **Layer 3** is the human-in-the-loop approval. **Layer 4** is the evaluation suite and override-pattern learning loop.

```mermaid
flowchart TD
    Disruption[Disruption Event] --> Engine

    subgraph layer1 [Layer 1 - Optimization Engine]
        Engine[OR-Tools CP-SAT]
        Engine --> Hard["Hard: HOS, Equipment, Weight, Time, Home"]
        Engine --> Soft["Soft: Deadhead, Miles, Rest, Market, Time-of-Day"]
        Engine --> EngineOut["Output: Schedule + Reassignments + Open Gaps"]
    end

    EngineOut --> G4[G4 Cascade Impact Check]
    EngineOut --> Supervisor

    subgraph layer2 [Layer 2 - LangGraph Supervisor + Gemini Agents]
        Supervisor[Supervisor]
        Supervisor --> Replan[Replanning Analyst]
        Supervisor --> Market[Market Intelligence]
        Supervisor --> Scout

        subgraph scoutGroup [Load Scout Pipeline]
            Scout[Load Scout]
            Scout --> G1[G1 Hard Constraint Filter]
            G1 --> G5[G5 Feasibility Check]
            G5 --> G3[G3 Rate Sanity Check]
            G3 --> ScoutScore["Cycle Profit Scoring + Reasoning"]
        end

        ScoutScore --> G2[G2 Profitability Floor]
        G2 --> Outreach[Broker Outreach]
        Supervisor --> Monitor[Schedule Monitor]
    end

    G4 --> HITL
    Outreach --> HITL

    HITL{Human Approval}
    HITL -->|Approve| Updated[Schedule Updated]
    HITL -->|Reject| Scout
    HITL -->|Override| Learn

    subgraph layer4 [Layer 4 - Evals and Learning]
        Scenarios[8 Scenario Suite]
        Quality[Decision Quality A-F]
        Learn[Override Pattern Analysis]
        Learn --> Weights[Weight Recommendations]
    end

    Updated --> Scenarios
    Updated --> Quality
```

<details>
<summary>ASCII fallback (if mermaid does not render)</summary>

```
Disruption Event
    ↓
Optimization Engine (OR-Tools CP-SAT)
    ↓
    ├── Hard Constraints (HOS, Equipment, Weight, Time, Home)
    ├── Soft Constraints (Deadhead, Miles, Rest, Market, Time-of-Day)
    └── Output: New Schedule + Open Gaps
    ↓
LangGraph Supervisor
    ↓
    ├── Replanning Analyst → Plain English Explanation
    ├── Market Intelligence → City Condition Analysis
    ├── Load Scout → Cycle Profit Scoring + Reasoning
    │   ├── Guardrail: Hard Constraint Filter
    │   ├── Guardrail: Feasibility Check
    │   ├── Guardrail: Rate Sanity Check
    │   ├── Guardrail: Profitability Floor
    │   └── Guardrail: Cascade Impact Check
    ├── Broker Outreach → Email + Negotiation Strategy
    └── Schedule Monitor → Proactive Opportunities
    ↓
Human-in-the-Loop Approval
    ↓
    ├── Approve → Schedule Updated
    ├── Reject → Next Best Option
    └── Override → Log + Learn
    ↓
Evals & Learning
    ├── 8 Scenario Test Suite
    ├── Decision Quality Scoring (A-F)
    └── Override Pattern Analysis → Weight Recommendations
```
</details>

## Agents

Five agents share a `DispatchState` TypedDict and are orchestrated by a LangGraph supervisor (`backend/agents/supervisor.py`).

- **Replanning Analyst (`replanning.py`)** — turns the engine's CP-SAT output (reassignments, cascades, HOS deltas) into a plain-English paragraph a dispatcher can read in five seconds. Cites specific drivers and miles, never reasons about loads it doesn't have data for.
- **Market Intelligence (`market_intel.py`)** — builds a "market brief" per open gap: capacity score of the current city, reachable destinations within the gap's window, off-peak / peak signal, and a `low / moderate / high opportunity` recommendation. Powered by deterministic SQL plus a one-line Gemini summary.
- **Load Scout (`load_scout.py`)** — for each open gap, applies G1 (hard constraints) → G5 (appointment feasibility) → G3 (rate sanity), then scores survivors with the carrier's weighted formula (deadhead penalty, mile fairness, rest buffer, market positioning, time of day). Gemini writes a 3-5 sentence explanation citing the actual sub-scores.
- **Broker Outreach (`broker_outreach.py`)** — drafts a structured email and a negotiation strategy for the selected load. Asks Gemini for a JSON envelope (`response_mime_type=application/json`) and parses it with `json.loads()` so there is no free-text scraping.
- **Schedule Monitor (`schedule_monitor.py`)** — runs proactively on a clock and flags drivers with imminent home-time, capacity-rich open gaps, or under-utilized days. Surfaces alerts in the dashboard's Schedule Monitor panel.

Each node is wrapped in a `@_with_trace` decorator so every action lands in `trace_log` with timing, component, event type, and a structured details blob.

## Demo Walkthrough

The canonical demo is a Monday-morning truck breakdown for driver Fam in Denver:

1. **Trigger.** From the Disruptions tab, pick `Fam (id=1)` and `Truck Breakdown`. Submit.
2. **Engine.** OR-Tools reassigns Fam's two Denver loads (LB1 Denver→Salt Lake City reefer, LB8 Denver→Albuquerque reefer) to Morales, who is empty and already in Denver. Cascade count: 0.
3. **Replanning.** A paragraph appears explaining *why* Morales: zero deadhead, dry HOS, equipment match, well within rolling 70-hour limit.
4. **Open gaps.** The optimizer surfaces 16 open gaps across the fleet — Morales' new tail in Salt Lake City, Powers' Houston gap, Raise's Atlanta gap, and so on.
5. **Market intel.** Each gap gets a brief: "Atlanta capacity 9/10, off-peak, high opportunity, reachable Nashville/Memphis/Jacksonville."
6. **Load scout.** For Raise's Atlanta gap, Scout filters the 18-row load board through G1/G5/G3, scores survivors, picks LB16 (Atlanta→Nashville reefer, $1300, zero deadhead, final score 74.9), and Gemini writes the reasoning.
7. **Guardrails.** G2 confirms the load is above the profitability floor. G4 confirmed the upstream reassignment didn't cascade.
8. **Broker outreach.** A formatted email and negotiation strategy appear in the Broker Outreach tab. The Approve button is the primary action; Reject is secondary.
9. **HITL.** Click Approve. The schedule updates, the load_scout decision lands in `agent_decisions` with quality grade `B`, and the trace log records every step end-to-end.

The full flow runs on a laptop in well under five seconds.

## Tech Stack

| Layer | Technology |
|---|---|
| Frontend | React 18 (single-file `frontend/app.jsx`) + Tailwind CSS via CDN, Babel Standalone for in-browser JSX, served by FastAPI as static files |
| Backend | FastAPI + Pydantic v2 + aiosqlite |
| Optimizer | Google OR-Tools CP-SAT |
| Agents | LangGraph (supervisor pattern) + LLM&dagger; |
| LLM | **Google Gemini** via `google-genai` |
| Database | SQLite (`truemile.db`, autocreated and seeded on startup) |
| Tests | pytest |

> &dagger; **Honest tech-stack note.** `PROJECT.md` and `.cursorrules` originally specified Claude Sonnet 4. The implementation uses **`gemini-2.5-flash`** (set in [`backend/config.py`](backend/config.py) as `GEMINI_MODEL`) because of API key availability during the build window. Prompts are LLM-portable — swapping back is a one-file change in [`backend/agents/llm_client.py`](backend/agents/llm_client.py). The 2.5 family's "thinking" pass is disabled (`thinking_budget=0`) so the full output-token budget reaches `response.text`.

## Quick Start

```bash
git clone https://github.com/weeklyweights-a11y/true-mile.git
cd true-mile

python -m venv venv
# Windows:
venv\Scripts\activate
# macOS / Linux:
source venv/bin/activate

pip install -r requirements.txt

cp .env.example .env
# Add your GOOGLE_API_KEY to .env

python -m uvicorn backend.main:app --reload
```

Open http://localhost:8000.

The lifespan handler in [`backend/main.py`](backend/main.py) creates the SQLite schema and seeds canonical demo data on every startup. To reseed from scratch, stop the server, delete `truemile.db`, and restart:

```bash
# Windows
del truemile.db
# macOS / Linux
rm truemile.db
```

## Running Evaluations

The 8-scenario suite covers truck breakdowns at the same terminal, home-time changes, capacity-aware load selection (low and high), profitability floor blocks, cascade impact, HOS violations, and equipment mismatches.

```bash
# Via the running server
curl http://localhost:8000/api/v1/evals/run-scenarios

# Via pytest (same suite, no HTTP layer)
pytest tests/test_scenarios.py -v
```

Both must report 8/8 passed. The pytest path is the canonical CI gate.

The Evaluations tab in the dashboard runs the same suite and renders pass/fail glyphs, decision-quality grade distribution (A-F), and override pattern analysis with weight recommendations.

## Key Design Decisions

1. **Hybrid optimization + agents** — OR-Tools handles assignment because it is provably optimal under hard constraints; agents handle explanation, market reasoning, and broker negotiation because those require natural-language fluency that solvers don't have.
2. **Five guardrails at three boundaries** — G1, G3, G5 run inside Load Scout per-load before scoring; G2 runs once post-scoring; G4 runs at the supervisor on engine reassignments. Drawing them as a serial chain would mislead.
3. **Cycle profit, not load profit** — Scout scores by the *next 7 days of expected revenue*, not by the rate of the load in front of it. A $2.85/mi load to a low-capacity destination loses to a $2.45/mi load to a high-capacity one when the next-leg recapture is factored in.
4. **All operational parameters live in `carrier_settings`** — costs, weights, thresholds, equipment list. The Settings tab edits the table directly. Federal HOS limits are the only hardcoded numbers (they are law, not policy).
5. **Human-in-the-loop is the contract** — agents recommend, dispatchers decide. Every approve / reject / override is logged to `agent_decisions` with a quality grade, and overrides feed the weight-recommendation pattern analyzer.
6. **Trace everything** — `@_with_trace` decorator on every agent node writes timing, component, event type, and a JSON details blob to `trace_log`. The Trace Log tab is filterable and is the system's "show your work" surface.
7. **Single-file frontend** — `frontend/app.jsx` holds all 8 screens. Tailwind via CDN and Babel Standalone for in-browser JSX. The codebase stays readable because every screen is one click away.

## Competitive Context

Optimal Dynamics is the closest commercial product, and they sell a high-end optimization engine for large carriers. TrueMile is positioned a layer above that: it assumes you have an optimizer (or a planner with a spreadsheet), and the differentiating value is **explainable agent reasoning, guardrails, and a learning loop**. A small carrier running 8-50 trucks doesn't have a quant team to operate Optimal Dynamics; they have one dispatcher with a phone and a coffee. TrueMile's UX is built for that dispatcher.

## Production Considerations

This is a demo, not a production system. Before shipping:

- **Real load board integration** (DAT, Truckstop, project44) replaces the seeded `load_board` table.
- **ELD integration** (Geotab, Samsara, Motive) replaces the seeded HOS counters with live driver clocks.
- **Carrier TMS write-back** (McLeod, TMW, AscendTMS) so approved reassignments propagate to the system of record, not just our SQLite.
- **Postgres + per-carrier schemas** instead of a single SQLite file.
- **Authentication and per-carrier RBAC** — currently the API is unauthenticated for the demo.
- **Production agent observability** (LangSmith or equivalent) for trace replay, prompt debugging, and cost monitoring.
- **Gemini cost ceiling and rate limiting** — the prompts are short but a busy carrier will rack up calls fast.
- **CORS lockdown** — `backend/main.py` currently allows `*`; tighten to the dashboard origin in production.
- **Driver-app side** — dispatchers reassign, but the driver in the cab needs the new pickup pushed to a phone, not an email.

## Author

Built by [Bhargavi](https://github.com/Bhargavi2212).
