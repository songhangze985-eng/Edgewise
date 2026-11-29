"""Deliver events committed alongside a research consent transition."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from redis.asyncio import Redis

from app.core.document_updates import Unchanged, update_cached_document
from app.core.mongo_client import mongo_store
from app.research.event_delivery import deliver_research_event

PENDING_CONSENT_EVENTS = "research_consent_pending_events"
logger = logging.getLogger(__name__)


def stage_consent_event(record: dict[str, Any], consent: dict[str, Any], timestamp: str) -> None:
    event = "research.consent.granted" if consent["accepted"] else "research.consent.withdrawn"
    props = {"_consent_accepted_at": consent["accepted_at"]}
    if consent["accepted"]:
        props["version"] = consent["version"]
    item = {"event": event, "ts": timestamp, "props": props}
    key = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
    record.setdefault(PENDING_CONSENT_EVENTS, {})[key] = item


async def deliver_pending_consent_events(redis: Redis, user_id: str, user: dict[str, Any]) -> None:
    pending = user.get(PENDING_CONSENT_EVENTS) or {}
    completed = set()
    for key, item in sorted(pending.items(), key=lambda pair: pair[1]["ts"]):
        outcome = await deliver_research_event(redis, user_id, item, receipt_id=f"research:consent:{user_id}:{key}")
        if outcome["status"] in ("accepted", "duplicate"):
            completed.add(key)
    if not completed:
        return

    def acknowledge(current: dict[str, Any]) -> None | Unchanged[None]:
        outstanding = current.get(PENDING_CONSENT_EVENTS) or {}
        if completed.isdisjoint(outstanding):
            return Unchanged(None)
        current[PENDING_CONSENT_EVENTS] = {key: item for key, item in outstanding.items() if key not in completed}

    await update_cached_document(redis, f"user:{user_id}", acknowledge)


async def replay_pending_consent_events(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {PENDING_CONSENT_EVENTS: {"$exists": True, "$ne": {}}}
    if user_id is not None:
        filters["_id"] = f"user:{user_id}"
    async for user in mongo_store.collection("users").iter_documents(filters):
        try:
            await deliver_pending_consent_events(redis, user["_id"].removeprefix("user:"), user)
        except Exception:
            logger.exception("Research consent event recovery interrupted for %s", user["_id"])
