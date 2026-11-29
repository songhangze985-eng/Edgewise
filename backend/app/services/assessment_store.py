from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import key_to_collection_and_id, mongo_store
from app.core.redis_client import NULL_SENTINEL

_MAX_UPDATE_ATTEMPTS = 8


class AssessmentUpdateConflict(Exception):
    """The assessment changed repeatedly while applying an update."""


async def save_new_assessment(redis: Redis, record: dict[str, Any]) -> None:
    assessment_id = record["id"]
    await mongo_store.upsert_by_cache_key(f"assessment:{assessment_id}", record)
    await redis.zadd(
        f"user:{record['user_id']}:assessments",
        {assessment_id: datetime.fromisoformat(record["created_at"]).timestamp()},
    )


async def update_assessment(
    redis: Redis,
    user_id: str,
    assessment_id: str,
    change: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Apply a replayable change to the authoritative document using compare-and-set."""
    key = f"assessment:{assessment_id}"
    collection_name, document_id = key_to_collection_and_id(key)
    collection = mongo_store.collection(collection_name)

    for _ in range(_MAX_UPDATE_ATTEMPTS):
        stored = await collection.find_one({"_id": document_id})
        if stored is None:
            raw = await redis.get(key)
            if raw is None or raw == NULL_SENTINEL:
                raise KeyError("not_found")
            legacy = json.loads(raw)
            if legacy.get("user_id") != user_id:
                raise PermissionError("forbidden")
            await collection.insert_if_absent(document_id, {
                **legacy, "_cache_key": key, "_collection": collection_name,
            })
            continue
        if stored.get("user_id") != user_id:
            raise PermissionError("forbidden")

        record = {field: value for field, value in stored.items() if not field.startswith("_")}
        change(record)
        version = stored.get("_assessment_version", 0)
        result = await collection.update_one(
            {"_id": document_id,
             "_assessment_version": stored.get("_assessment_version", {"$exists": False}),
             "_updated_at": stored.get("_updated_at", {"$exists": False})},
            {"$set": {**record, "_assessment_version": version + 1}},
            upsert=False,
        )
        if result["matched_count"]:
            return record
    raise AssessmentUpdateConflict
