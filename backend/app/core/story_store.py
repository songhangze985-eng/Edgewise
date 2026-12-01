"""Restore only older stories with evidence that they were still active in Redis."""

import json
from typing import Any

from redis.asyncio import Redis

from app.core.account_records import AccountRecords
from app.core.mongo_client import MongoDocumentStore, key_to_collection_and_id, mongo_store
from app.core.storage_keys import STORY_DOC_TYPE, STORY_KEY_PREFIX, USER_STORIES_SUFFIX

story_records = AccountRecords(STORY_KEY_PREFIX, STORY_DOC_TYPE, USER_STORIES_SUFFIX)


async def _cached_story(redis: Redis, key: str) -> dict[str, Any]:
    try:
        value = json.loads(await redis.get(key) or "null")
    except (UnicodeDecodeError, ValueError):
        return {}
    return {field: item for field, item in value.items() if not field.startswith("_")} if isinstance(value, dict) else {}


async def import_legacy_story(
    redis: Redis, store: MongoDocumentStore, key: str, *, indexed_owner: str | None = None,
) -> bool:
    story_id = key.removeprefix(STORY_KEY_PREFIX)
    existing = await store.find_by_cache_key(key)
    if existing is not None and existing.get("doc_type") == STORY_DOC_TYPE:
        return False

    cache = await _cached_story(redis, key) if indexed_owner is None or existing is None else {}
    cache_owner = cache.get("user_id") if cache.get("id") == story_id else None
    active_owner = indexed_owner or cache_owner
    if not story_id or not isinstance(active_owner, str) or not active_owner:
        return False
    if existing is not None and existing.get("deleted") is True:
        await story_records.remove_legacy(redis, active_owner, story_id)
        return False

    row = existing if existing is not None else cache
    if row.get("user_id") != active_owner or row.get("id") != story_id:
        return False
    if existing is None:
        return await story_records.insert_legacy(store, key, row)

    collection, document_id = key_to_collection_and_id(key)
    changed = await store.collection(collection).update_one(
        {"_id": document_id, "user_id": active_owner, "doc_type": {"$exists": False}, "deleted": {"$ne": True}},
        {"$set": {"doc_type": STORY_DOC_TYPE}}, upsert=False,
    )
    return bool(changed["matched_count"])


async def load_story_for_owner(redis: Redis, user_id: str, story_id: str) -> dict[str, Any] | None:
    key = story_records.key(story_id)
    existing = await mongo_store.find_by_cache_key(key)
    if existing is None or (existing.get("user_id") == user_id and existing.get("doc_type") != STORY_DOC_TYPE):
        is_indexed = await redis.sismember(story_records.legacy_index_key(user_id), story_id)
        await import_legacy_story(redis, mongo_store, key, indexed_owner=user_id if is_indexed else None)
        existing = await mongo_store.find_by_cache_key(key)
    if existing and existing.get("doc_type") == STORY_DOC_TYPE and existing.get("user_id") == user_id:
        return existing
    return None
