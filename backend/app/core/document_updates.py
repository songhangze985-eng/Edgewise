from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from inspect import isawaitable
from typing import Any, Generic, TypeVar

from redis.asyncio import Redis

from app.core.mongo_client import key_to_collection_and_id, mongo_store
from app.core.redis_client import NULL_SENTINEL, refresh_json_cache

_MAX_UPDATE_ATTEMPTS = 8
_ChangeResult = TypeVar("_ChangeResult")


class DocumentUpdateConflict(Exception):
    """A document changed repeatedly while applying an update."""


@dataclass(frozen=True)
class Unchanged(Generic[_ChangeResult]):
    """Return an authoritative result without committing a new document revision."""

    result: _ChangeResult


DocumentChange = Callable[
    [dict[str, Any]], _ChangeResult | Unchanged[_ChangeResult] | Awaitable[_ChangeResult | Unchanged[_ChangeResult]]
]


async def update_document(
    redis: Redis, key: str, change: DocumentChange[_ChangeResult], *, initial: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], _ChangeResult, bool] | None:
    """Apply a replayable change to the durable record without overwriting a newer revision."""
    collection_name, document_id = key_to_collection_and_id(key)
    collection = mongo_store.collection(collection_name)

    for _ in range(_MAX_UPDATE_ATTEMPTS):
        stored = await collection.find_one({"_id": document_id})
        source = stored
        if source is None:
            raw = await redis.get(key)
            source = initial if raw is None or raw == NULL_SENTINEL else json.loads(raw)
            if source is None:
                return None
        record = {field: value for field, value in source.items() if not field.startswith("_")}
        original_fields = set(record)
        output = change(record)
        if isawaitable(output):
            output = await output
        if isinstance(output, Unchanged):
            return record, output.result, False

        if stored is None:
            if await collection.insert_if_absent(document_id, {
                **record, "_cache_key": key, "_collection": collection_name, "_document_version": 1,
            }):
                return record, output, True
            continue

        version = stored.get("_document_version", 0)
        changes: dict[str, Any] = {"$set": {**record, "_document_version": version + 1}}
        removed = original_fields - record.keys()
        if removed:
            changes["$unset"] = dict.fromkeys(removed, "")
        result = await collection.update_one(
            {"_id": document_id,
             "_document_version": stored.get("_document_version", {"$exists": False}),
             "_updated_at": stored.get("_updated_at", {"$exists": False})},
            changes,
            upsert=False,
        )
        if result["matched_count"]:
            return record, output, True
    raise DocumentUpdateConflict


async def update_cached_document(
    redis: Redis, key: str, change: DocumentChange[_ChangeResult]
) -> tuple[dict[str, Any], _ChangeResult, bool] | None:
    updated = await update_document(redis, key, change)
    if updated is not None and updated[2]:
        await refresh_json_cache(redis, key)
    return updated
