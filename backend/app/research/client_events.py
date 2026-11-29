"""Validate client events before admitting them to research delivery."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import ValidationError
from redis.asyncio import Redis

from app.core.redis_client import get_json
from app.models.schemas import ResearchClientEvent
from app.research.event_delivery import deliver_research_event
from app.research.events import (
    ALLOWED_CLIENT_EVENTS,
    get_survey_offer,
    session_matches_consent_cycle,
    user_has_research_consent,
)


async def ingest_client_events(
    redis: Redis,
    user_id: str,
    events: list[Any],
    *,
    outcomes: list[dict[str, Any]] | None = None,
) -> list[str]:
    ids: list[str] = []
    for item in events:
        try:
            item = ResearchClientEvent.model_validate(item).model_dump()
        except ValidationError:
            if outcomes is not None:
                outcomes.append({"status": "rejected", "reason": "invalid_event"})
            continue
        event_name = item.get("event")
        if not event_name or event_name not in ALLOWED_CLIENT_EVENTS:
            if outcomes is not None:
                outcomes.append({"status": "rejected", "reason": "event_not_allowed"})
            continue
        props = item.get("props") if isinstance(item.get("props"), dict) else {}
        user_data = await get_json(redis, f"user:{user_id}")
        consent = (user_data or {}).get("research_consent") or {}
        if user_has_research_consent(user_data):
            cycle = props.get("_consent_accepted_at")
            if (cycle is not None and cycle != consent.get("accepted_at")) or (cycle is None and consent.get("had_declined")):
                if outcomes is not None:
                    outcomes.append({"status": "rejected", "reason": "consent_cycle_mismatch"})
                continue
            if not await session_matches_consent_cycle(redis, user_id, props, consent):
                if outcomes is not None:
                    outcomes.append({"status": "rejected", "reason": "session_outside_consent_cycle"})
                continue
        else:
            if outcomes is not None:
                outcomes.append({"status": "rejected", "reason": "consent_required"})
            continue

        if event_name == "survey.shown" and "offer_event_id" in props:
            if not await _matches_survey_offer(user_id, consent.get("accepted_at"), props):
                if outcomes is not None:
                    outcomes.append({"status": "rejected", "reason": "survey_offer_mismatch"})
                continue

        outcome = await _process_client_event(redis, user_id, item)
        if outcome.get("event_id"):
            ids.append(outcome["event_id"])
        if outcomes is not None:
            outcomes.append(outcome)
    return ids


async def _matches_survey_offer(user_id: str, cycle: str | None, props: dict[str, Any]) -> bool:
    offered = await get_survey_offer(user_id, cycle, props["offer_event_id"])
    return bool(
        offered and offered.get("item_ids") == props.get("item_ids")
        and offered.get("survey_version") == props.get("survey_version")
    )


async def _process_client_event(redis: Redis, user_id: str, item: dict[str, Any]) -> dict[str, Any]:
    client_id = item["props"].get("_client_event_id")
    receipt_id = None
    if client_id is not None:
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 80:
            return {"status": "rejected", "reason": "invalid_client_event_id"}
        identity = json.dumps([user_id, client_id])
        receipt_id = "research:receipt:" + hashlib.sha256(identity.encode()).hexdigest()
    outcome = await deliver_research_event(redis, user_id, item, receipt_id=receipt_id)
    if outcome.get("reason") == "event_receipt_conflict":
        return {"status": "rejected", "reason": "client_event_id_conflict"}
    return outcome
