"""Pytest wrapper around backend.evals.scenarios.run_all_scenarios.

The 8 scenario tests are the canonical Phase 4 acceptance bar; running them
here lets ``pytest tests/`` exercise the full pipeline + guardrails + direct
unit tests in one shot.
"""

from __future__ import annotations

import asyncio

import pytest

from backend.database import init_db
from backend.evals.scenarios import run_all_scenarios


@pytest.mark.asyncio
async def test_all_scenarios() -> None:
    """All 8 Phase 4 scenarios must pass."""
    await init_db()
    summary = await run_all_scenarios()
    assert summary["passed"] == 8, (
        f"expected 8 passed, got {summary['passed']}; "
        f"results=\n" +
        "\n".join(
            f"  - {r['name']}: passed={r['passed']} "
            f"actual={r['actual']!r} error={r.get('error')}"
            for r in summary["results"]
        )
    )


if __name__ == "__main__":
    summary = asyncio.run(_main())
    print(summary)


async def _main() -> dict:
    await init_db()
    return await run_all_scenarios()
