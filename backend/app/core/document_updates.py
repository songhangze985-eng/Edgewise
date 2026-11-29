from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, TypeVar

from redis.asyncio import Redis

from app.core.mongo_client import key_to_collection_and_id, mongo_store
from app.core.redis_client import NULL_SENTINEL

_MAX_UPDATE_ATTEMPTS = 8
_ChangeResult = TypeVar("_ChangeResult")


class DocumentUpdateConflict(Exception):
    """A document changed repeatedly while applying an update."""


async def update_document(
    redis: Redis, key: str, change: Callable[[dict[str, Any]], _ChangeResult]
) -> tuple[dict[str, Any], _ChangeResult] | None:
    """Apply a replayable change to the durable record without overwriting a newer revision."""
    collection_name, document_id = key_to_collection_and_id(key)
    collection = mongo_store.collection(collection_name)

    for _ in range(_MAX_UPDATE_ATTEMPTS):
        stored = await collection.find_one({"_id": document_id})
        if stored is None:
            raw = await redis.get(key)
            if raw is None or raw == NULL_SENTINEL:
                return None
            record = json.loads(raw)
            output = change(record)
            if await collection.insert_if_absent(document_id, {
                **record, "_cache_key": key, "_collection": collection_name, "_document_version": 1,
            }):
                return record, output
            continue

        record = {field: value for field, value in stored.items() if not field.startswith("_")}
        output = change(record)
        version = stored.get("_document_version", 0)
        result = await collection.update_one(
            {"_id": document_id,
             "_document_version": stored.get("_document_version", {"$exists": False}),
             "_updated_at": stored.get("_updated_at", {"$exists": False})},
            {"$set": {**record, "_document_version": version + 1}},
            upsert=False,
        )
        if result["matched_count"]:
            return record, output
    raise DocumentUpdateConflict
