"""Publish and confirm research events staged in committed story changes."""

import logging
from typing import Any

from redis.asyncio import Redis

from app.core.document_updates import Unchanged, update_document
from app.core.mongo_client import key_to_collection_and_id, mongo_store
from app.core.storage_keys import STORY_EVENT_OWNER, STORY_EVENT_QUEUE, STORY_KEY_PREFIX
from app.research.pipeline import deliver_committed_story_event

logger = logging.getLogger(__name__)


async def publish_story_events(redis: Redis, key: str) -> None:
    try:
        row = await mongo_store.find_by_cache_key(key)
        if row is not None and row.get(STORY_EVENT_QUEUE):
            await _publish(redis, key, row)
    except Exception:
        logger.exception("Story research delivery interrupted for %s", key)


async def replay_pending_story_events(redis: Redis, user_id: str | None = None) -> None:
    collection, _ = key_to_collection_and_id(STORY_KEY_PREFIX)
    owner_filter = user_id if user_id is not None else {"$exists": True}
    async for row in mongo_store.collection(collection).iter_documents({STORY_EVENT_OWNER: owner_filter}):
        try:
            await _publish(redis, row["_id"], row)
        except Exception:
            logger.exception("Story research delivery interrupted for %s", row["_id"])


async def _publish(redis: Redis, key: str, row: dict[str, Any]) -> None:
    owner = row[STORY_EVENT_OWNER]
    completed = set()
    for batch in row[STORY_EVENT_QUEUE]:
        for item in batch["events"]:
            outcome = await deliver_committed_story_event(
                redis, owner, item, receipt_id=f"research:{key}:{batch['id']}:{item['event']}",
            )
            if outcome["status"] not in ("accepted", "duplicate"):
                break
        else:
            completed.add(batch["id"])
            continue
        break

    if not completed:
        return

    def acknowledge(current):
        pending = current.get(STORY_EVENT_QUEUE) or []
        remaining = [batch for batch in pending if batch["id"] not in completed]
        if current.get(STORY_EVENT_OWNER) != owner or len(remaining) == len(pending):
            return Unchanged(None)
        if remaining:
            current[STORY_EVENT_QUEUE] = remaining
        else:
            current.pop(STORY_EVENT_QUEUE)
            current.pop(STORY_EVENT_OWNER)

    await update_document(redis, key, acknowledge)
