"""Derived research fields and their evidence in the current consent cycle."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import mongo_store
from app.core.redis_client import get_json
from app.research.counter_receipts import preserve_counter_receipt
from app.research.keys import RULE_VERSION, auto_hash_key, auto_meta_key, consent_cycle_storage_id


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _storage_id_for_consent(user_id: str, consent: dict[str, Any]) -> str:
    if consent.get("had_declined"):
        return consent_cycle_storage_id(user_id, consent.get("accepted_at") or "unknown")
    return user_id


async def _auto_storage_id(redis: Redis, user_id: str) -> str:
    user = await get_json(redis, f"user:{user_id}") or {}
    return _storage_id_for_consent(user_id, user.get("research_consent") or {})


async def get_auto_value_raw(redis: Redis, user_id: str, field: str) -> str | None:
    storage_id = await _auto_storage_id(redis, user_id)
    key = auto_hash_key(storage_id)
    doc = await mongo_store.find_by_cache_key(key)
    fields = (doc or {}).get("fields") or {}
    if field in fields:
        value = fields[field]
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return await redis.hget(key, field)


async def set_auto_field(
    redis: Redis,
    user_id: str,
    field: str,
    value: Any,
    *,
    source_event_id: str | None = None,
) -> None:
    await set_auto_fields(redis, user_id, {field: value}, source_event_id=source_event_id)


async def set_auto_fields(
    redis: Redis,
    user_id: str,
    fields: dict[str, Any],
    *,
    source_event_id: str | None = None,
    consent: dict[str, Any] | None = None,
) -> None:
    """Persist fields together under one consent scope."""
    storage_id = (
        await _auto_storage_id(redis, user_id) if consent is None else _storage_id_for_consent(user_id, consent)
    )
    key, meta_key = auto_hash_key(storage_id), auto_meta_key(storage_id)
    meta = {
        "computed_at": _now_iso(),
        "rule_version": RULE_VERSION,
        "source_event_id": source_event_id,
    }
    await mongo_store.update_nested_fields(
        key, nested_attr="fields", updates=fields,
        base_fields={"user_id": user_id, "doc_type": "research_auto",
                     **{f"metadata.{field}": meta for field in fields}},
    )
    serialized_meta = json.dumps(meta, ensure_ascii=False)
    for field, value in fields.items():
        serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        await redis.hset(key, field, serialized)
        await redis.hset(meta_key, field, serialized_meta)


async def increment_auto_counter(
    redis: Redis, user_id: str, field: str, source_event_id: str | None, *,
    aliases: tuple[str, ...] = (), receipt_id: str | None = None, consent: dict[str, Any] | None = None,
) -> None:
    storage_id = (
        await _auto_storage_id(redis, user_id) if consent is None else _storage_id_for_consent(user_id, consent)
    )
    key, meta_key = auto_hash_key(storage_id), auto_meta_key(storage_id)
    collection = mongo_store.collection("surveys")
    path = f"fields.{field}"
    names = (field, *aliases)
    while True:
        doc = await collection.find_one({"_id": key})
        if doc is None:
            await collection.insert_if_absent(key, {
                "_cache_key": key, "_collection": "surveys", "user_id": user_id, "doc_type": "research_auto",
            })
            continue
        fields = doc.get("fields") or {}
        previous = (doc.get("_counter_receipts") or {}).get(field)
        if receipt_id and await _counter_already_applied(doc, names, previous, receipt_id, source_event_id):
            return
        if field in fields:
            baseline = fields[field]
            expected = baseline
        else:
            raw = await redis.hget(key, field)
            baseline = json.loads(raw) if raw else 0
            expected = {"$exists": False}
        if previous:
            await preserve_counter_receipt(previous, phase="dispatching")
        count = int(baseline or 0) + 1
        meta = {"computed_at": _now_iso(), "rule_version": RULE_VERSION, "source_event_id": source_event_id}
        updates = {f"fields.{name}": count for name in names}
        updates.update({f"metadata.{name}": meta for name in names})
        updates[f"_counter_receipts.{field}"] = (
            {"receipt_id": receipt_id, "event_id": source_event_id} if receipt_id else None
        )
        result = await collection.update_one({"_id": key, path: expected}, {"$set": updates}, upsert=False)
        if result["matched_count"]:
            break

    serialized_meta = json.dumps(meta, ensure_ascii=False)
    for name in names:
        await redis.hset(key, name, str(count))
        await redis.hset(meta_key, name, serialized_meta)


async def _legacy_auto_cache(redis: Redis, key: str) -> dict[str, Any]:
    raw = await redis.hgetall(key)
    result = {}
    for field, value in raw.items():
        try:
            result[field] = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            result[field] = value
    return result


async def _read_auto_hash(redis: Redis, key: str) -> dict[str, Any]:
    doc = await mongo_store.find_by_cache_key(key) or {}
    return {**(await _legacy_auto_cache(redis, key)), **(doc.get("fields") or {})}


async def get_auto_fields(redis: Redis, user_id: str) -> dict[str, Any]:
    return await _read_auto_hash(redis, auto_hash_key(await _auto_storage_id(redis, user_id)))


async def get_auto_metadata(redis: Redis, user_id: str) -> dict[str, Any]:
    storage_id = await _auto_storage_id(redis, user_id)
    doc = await mongo_store.find_by_cache_key(auto_hash_key(storage_id)) or {}
    old = await _read_auto_hash(redis, auto_meta_key(storage_id))
    return {**old, **(doc.get("metadata") or {})}


async def get_auto_snapshot(redis: Redis, user_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    storage_id = await _auto_storage_id(redis, user_id)
    key = auto_hash_key(storage_id)
    doc = await mongo_store.find_by_cache_key(key) or {}
    auto = {**(await _legacy_auto_cache(redis, key)), **(doc.get("fields") or {})}
    meta = {**(await _read_auto_hash(redis, auto_meta_key(storage_id))), **(doc.get("metadata") or {})}
    return auto, meta


async def _counter_already_applied(
    doc: dict[str, Any], names: tuple[str, ...], previous: dict[str, Any] | None,
    receipt_id: str, event_id: str | None,
) -> bool:
    if previous == {"receipt_id": receipt_id, "event_id": event_id}:
        return True
    if previous is None and event_id is not None:
        # Older counters may have provenance without the current receipt marker.
        fields = doc.get("fields") or {}
        metadata = doc.get("metadata") or {}
        count = fields.get(names[0])
        if type(count) is int and all(
            fields.get(name) == count and (metadata.get(name) or {}).get("source_event_id") == event_id
            for name in names
        ):
            return True
    # Read the receipt after the counter snapshot. A newer increment saves the displaced receipt
    # before replacing the counter evidence. A write racing this snapshot fails the counter CAS.
    receipt = await mongo_store.collection("system_indexes").find_one({
        "_id": receipt_id, "doc_type": "research_event_receipt", "event_id": event_id,
    }) or {}
    return (
        receipt.get("counter_saved") is True
        or receipt.get("phase") in ("derived", "triggering_survey")
        or receipt.get("status") == "accepted"
    )
