from __future__ import annotations

from typing import Any

SESSION_RESEARCH_DELIVERIES = "research_followup_deliveries"
SESSION_RESEARCH_ACTORS = "research_delivery_actor_ids"


def session_without_research_deliveries(session: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value for key, value in session.items() if key not in (SESSION_RESEARCH_DELIVERIES, SESSION_RESEARCH_ACTORS)
    }
