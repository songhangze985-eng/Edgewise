from __future__ import annotations

from typing import Any

SESSION_RESEARCH_DELIVERIES = "research_followup_deliveries"


def session_without_research_deliveries(session: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in session.items() if key != SESSION_RESEARCH_DELIVERIES}
