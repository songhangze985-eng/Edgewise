"""Durable schedule records and import of historical Redis hashes."""

from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import MongoDocumentStore, key_to_collection_and_id, mongo_store
from app.core.storage_keys import SCHEDULE_DOC_TYPE, SCHEDULE_KEY_PREFIX, USER_SCHEDULE_SUFFIX


def schedule_key(schedule_id: str) -> str:
    return SCHEDULE_KEY_PREFIX + schedule_id


def schedule_time_score(value: str) -> float:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


async def remove_legacy_schedule(redis: Redis, user_id: str, schedule_id: str) -> None:
    await redis.delete(schedule_key(schedule_id))
    await redis.zrem(f"user:{user_id}{USER_SCHEDULE_SUFFIX}", schedule_id)


async def import_legacy_schedule(redis: Redis, store: MongoDocumentStore, key: str) -> bool:
    def decode(value: str | bytes) -> str:
        return value.decode() if isinstance(value, bytes) else value

    decoded = {decode(name): decode(value) for name, value in (await redis.hgetall(key)).items()}
    row = {name: value for name, value in decoded.items() if not name.startswith("_")}
    schedule_id = key.removeprefix(SCHEDULE_KEY_PREFIX)
    user_id = row.get("user_id")
    if not schedule_id or row.get("id") != schedule_id or not user_id:
        return False

    existing = await store.find_by_cache_key(key)
    if existing is not None:
        if existing.get("deleted") is True:
            await remove_legacy_schedule(redis, user_id, schedule_id)
        return False

    collection, document_id = key_to_collection_and_id(key)
    return await store.collection(collection).insert_if_absent(document_id, {
        **row,
        "doc_type": SCHEDULE_DOC_TYPE,
        "at_score": schedule_time_score(row["at"].strip()),
        "_cache_key": key,
        "_collection": collection,
    })


async def load_schedule(redis: Redis, schedule_id: str) -> dict[str, Any] | None:
    key = schedule_key(schedule_id)
    stored = await mongo_store.find_by_cache_key(key)
    if stored is not None:
        return stored
    await import_legacy_schedule(redis, mongo_store, key)
    return await mongo_store.find_by_cache_key(key)


async def list_schedule_records(user_id: str) -> list[dict[str, Any]]:
    collection, _ = key_to_collection_and_id(SCHEDULE_KEY_PREFIX)
    rows = mongo_store.collection(collection).iter_documents({"doc_type": SCHEDULE_DOC_TYPE, "user_id": user_id})
    return sorted([row async for row in rows], key=lambda row: (row["at_score"], row["id"]))
