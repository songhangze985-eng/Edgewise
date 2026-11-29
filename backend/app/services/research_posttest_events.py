"""Publish the opening event recorded on a completed posttest submission."""

from __future__ import annotations

import logging
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import mongo_store
from app.research.event_delivery import deliver_research_event

POSTTEST_SUBMISSION_DOC_TYPE = "posttest_submission_receipt"
logger = logging.getLogger(__name__)


def posttest_submission_key(user_id: str) -> str:
    return f"research:posttest-submission:{user_id}"


async def deliver_posttest_open(redis: Redis, receipt: dict[str, Any]) -> None:
    event = receipt.get("open_event")
    if event is None:
        return
    user_id, session_id = receipt["user_id"], receipt["session_id"]
    try:
        outcome = await deliver_research_event(redis, user_id, event, receipt_id=f"research:posttest-open:{session_id}")
        if outcome["status"] in ("accepted", "duplicate") or outcome.get("reason") == "consent_required":
            await mongo_store.collection("system_indexes").update_one(
                {"_id": posttest_submission_key(user_id), "session_id": session_id,
                 "status": "completed", "open_event": {"$ne": None}},
                {"$set": {"open_event": None}},
                upsert=False,
            )
    except Exception:
        logger.exception("Posttest opening event remains pending for session %s", session_id)


async def replay_pending_posttest_events(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {
        "doc_type": POSTTEST_SUBMISSION_DOC_TYPE, "status": "completed",
        "open_event": {"$exists": True, "$ne": None},
    }
    if user_id is not None:
        filters["_id"] = posttest_submission_key(user_id)
    async for receipt in mongo_store.collection("system_indexes").iter_documents(filters):
        await deliver_posttest_open(redis, receipt)
