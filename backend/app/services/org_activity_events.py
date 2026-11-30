"""Publish research events from committed institutional activity records."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import ORG_MENTOR_SHARE_DOC_TYPE, ORG_WORKSHOP_COMPLETION_DOC_TYPE, mongo_store
from app.core.redis_client import get_durable_json
from app.research.event_delivery import deliver_research_event
from app.research.events import user_has_research_consent

logger = logging.getLogger(__name__)


async def build_org_activity_event(
    redis: Redis, user_id: str, event: str, props: dict[str, Any],
) -> dict[str, Any]:
    account = await get_durable_json(redis, f"user:{user_id}")
    cycle = account["research_consent"].get("accepted_at") if user_has_research_consent(account) else None
    return {"event": event, "ts": datetime.now(timezone.utc).isoformat(), "consent_cycle": cycle, "props": props}


async def publish_pending_org_activity(redis: Redis, activity: dict[str, Any]) -> None:
    if not activity["event_pending"]:
        return
    try:
        outcome = await deliver_research_event(
            redis, activity["user_id"], activity["event"],
            receipt_id=f"research:{activity['_id']}", dispatch=False,
        )
        if outcome["status"] in ("accepted", "duplicate"):
            await mongo_store.collection("system_indexes").update_one(
                {"_id": activity["_id"], "event_pending": True},
                {"$set": {"event": None, "event_pending": False}}, upsert=False,
            )
    except Exception:
        logger.exception("Institution activity event remains pending for %s", activity["_id"])


async def replay_pending_org_activity(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {
        "doc_type": {"$in": [ORG_WORKSHOP_COMPLETION_DOC_TYPE, ORG_MENTOR_SHARE_DOC_TYPE]},
        "event_pending": True,
    }
    if user_id is not None:
        filters["user_id"] = user_id
    async for activity in mongo_store.collection("system_indexes").iter_documents(filters):
        await publish_pending_org_activity(redis, activity)
