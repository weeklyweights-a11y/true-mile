"""Application configuration: env loading, federal HOS constants, DB path.

Operational parameters (costs, weights, thresholds) live in the carrier_settings
table per the no-hardcoding rule. The constants in this module are either
federal law (HOS limits) or infrastructure (DB path) and therefore allowed.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent

DATABASE_PATH: Path = PROJECT_ROOT / "truemile.db"

# Federal Hours-of-Service limits (49 CFR 395). Constants because they are law,
# not carrier policy; they apply to every carrier identically.
MAX_DRIVING_HOURS: int = 11
MANDATORY_REST_HOURS: int = 10
BREAK_AFTER_HOURS: int = 8
ROLLING_WINDOW_HOURS: int = 70
ROLLING_WINDOW_DAYS: int = 8
RESTART_HOURS: int = 34

# Phase 3 swaps Claude for Gemini per user direction; the swap is documented
# in docs/PHASE_3_COMPLETE.md. The ANTHROPIC_API_KEY env var is intentionally
# not loaded here — restoring Claude is a one-file change in
# backend/agents/llm_client.py if needed.
GOOGLE_API_KEY: str | None = os.getenv("GOOGLE_API_KEY")
GEMINI_MODEL: str = "gemini-2.5-flash"

API_PREFIX: str = "/api/v1"
