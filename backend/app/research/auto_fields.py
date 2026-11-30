"""Derived research fields and their evidence in the current consent cycle."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import mongo_store
from app.core.redis_client import get_durable_json, get_json
from app.research.counter_receipts import preserve_counter_receipt
from app.research.events import stream_position, user_has_research_consent
from app.research.keys import RULE_VERSION, auto_hash_key, auto_meta_key, consent_cycle_storage_id

_PENDING_ACTIVATION = "_pending_qualified_activation"
_ACTIVATION_INPUTS = (
    "F2a", "answered_before_feedback", "revision_action", "feedback_viewed", "qualified_activation", "entry_task_tag",
)


def _source_metadata(event_id: str | None) -> dict[str, Any]:
    return {
        "computed_at": datetime.now(timezone.utc).isoformat(),
        "rule_version": RULE_VERSION,
        "source_event_id": event_id,
    }


def _storage_id_for_consent(user_id: str, consent: dict[str, Any]) -> str:
    if consent.get("had_declined"):
        return consent_cycle_storage_id(user_id, consent.get("accepted_at") or "unknown")
    return user_id


async def _auto_storage_id(redis: Redis, user_id: str) -> str:
    user = await get_json(redis, f"user:{user_id}") or {}
    return _storage_id_for_consent(user_id, user.get("research_consent") or {})


async def _get_or_create_auto_document(key: str, user_id: str) -> dict[str, Any]:
    records = mongo_store.collection("surveys")
    while (doc := await records.find_one({"_id": key})) is None:
        await records.insert_if_absent(key, {
            "_cache_key": key, "_collection": "surveys", "user_id": user_id, "doc_type": "research_auto",
        })
    return doc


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
    meta = _source_metadata(source_event_id)
    await mongo_store.update_nested_fields(
        key, nested_attr="fields", updates=fields,
        base_fields={"user_id": user_id, "doc_type": "research_auto",
                     **{f"metadata.{field}": meta for field in fields}},
    )
    await _cache_fields(redis, key, meta_key, fields, meta)


async def _cache_fields(redis: Redis, key: str, meta_key: str, fields: dict[str, Any], meta: dict[str, Any]) -> None:
    serialized_meta = json.dumps(meta, ensure_ascii=False)
    for field, value in fields.items():
        serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        await redis.hset(key, field, serialized)
        await redis.hset(meta_key, field, serialized_meta)


def _already_newer(current_id: str | None, event_id: str | None) -> bool:
    if event_id is None:
        return False
    current, incoming = stream_position(current_id), stream_position(event_id)
    return current_id == event_id or (current is not None and incoming is not None and current > incoming)


async def record_feedback_view(
    redis: Redis, user_id: str, event_id: str | None, *, consent: dict[str, Any] | None,
) -> None:
    storage_id = (
        await _auto_storage_id(redis, user_id) if consent is None else _storage_id_for_consent(user_id, consent)
    )
    key, meta_key = auto_hash_key(storage_id), auto_meta_key(storage_id)
    records = mongo_store.collection("surveys")
    while True:
        doc = await _get_or_create_auto_document(key, user_id)
        previous = ((doc.get("metadata") or {}).get("feedback_viewed") or {}).get("source_event_id")
        if _already_newer(previous, event_id):
            return
        meta = _source_metadata(event_id)
        result = await records.update_one(
            {"_id": key, "metadata.feedback_viewed.source_event_id": previous},
            {"$set": {"fields.feedback_viewed": 1, "metadata.feedback_viewed": meta}}, upsert=False,
        )
        if result["matched_count"]:
            await _cache_fields(redis, key, meta_key, {"feedback_viewed": 1}, meta)
            return


async def record_qualified_activation(
    redis: Redis, user_id: str, event_id: str | None, *,
    consent: dict[str, Any] | None, inviter_id: str | None, trigger_field: str,
) -> dict[str, Any] | None:
    """Commit qualification, its source, and any pending delivery in one consent-scoped update."""
    if consent is None:
        user = await get_durable_json(redis, f"user:{user_id}") or {}
        consent = user.get("research_consent") or {}
    storage_id = _storage_id_for_consent(user_id, consent)
    key, meta_key = auto_hash_key(storage_id), auto_meta_key(storage_id)
    records = mongo_store.collection("surveys")
    while True:
        doc = await _get_or_create_auto_document(key, user_id)
        if event_id is not None and ((doc.get("metadata") or {}).get(trigger_field) or {}).get("source_event_id") != event_id:
            return None
        fields = doc.get("fields") or {}
        auto = {**await _legacy_auto_cache(redis, key), **fields}
        if auto.get("qualified_activation") == 1:
            return None
        answered = auto.get("F2a") == 1 or auto.get("answered_before_feedback") == 1
        revised = auto.get("revision_action") in ("revised", "rejected_with_reason")
        qualified = answered and revised and auto.get("feedback_viewed") == 1
        if not qualified and "qualified_activation" in auto:
            return None

        meta = _source_metadata(event_id)
        updates: dict[str, Any] = {
            "fields.qualified_activation": int(qualified), "metadata.qualified_activation": meta,
        }
        pending = None
        if qualified:
            task = auto.get("entry_task_tag")
            if isinstance(fields.get("entry_task_tag"), str):
                try:
                    task = json.loads(task)
                except (json.JSONDecodeError, TypeError):
                    pass
            task_slug = task.strip() if isinstance(task, str) else ""
            if task_slug or inviter_id:
                pending = {"task_slug": task_slug, "occurred_at": meta["computed_at"], "source_event_id": event_id}
                if inviter_id:
                    inviter = await get_durable_json(redis, f"user:{inviter_id}") or {}
                    referral = {"inviter_id": inviter_id, "incentive": inviter.get("referral_incentive") or "none"}
                    if user_has_research_consent(inviter):
                        referral["cycles"] = {
                            "_consent_accepted_at": inviter["research_consent"].get("accepted_at"),
                            "_invitee_consent_accepted_at": consent.get("accepted_at"),
                        }
                    pending["referral"] = referral
                updates[_PENDING_ACTIVATION] = pending

        expected = {f"fields.{name}": fields.get(name, {"$exists": False}) for name in _ACTIVATION_INPUTS}
        if event_id is not None:
            expected[f"metadata.{trigger_field}.source_event_id"] = event_id
        result = await records.update_one({"_id": key, **expected}, {"$set": updates}, upsert=False)
        if result["matched_count"]:
            if qualified:
                await _cache_fields(redis, key, meta_key, {"qualified_activation": 1}, meta)
            elif await redis.hsetnx(key, "qualified_activation", "0"):
                await redis.hsetnx(meta_key, "qualified_activation", json.dumps(meta, ensure_ascii=False))
            return {"key": key, "user_id": user_id, **pending} if pending else None


async def pending_qualified_activations(user_id: str | None) -> AsyncIterator[dict[str, Any]]:
    filters = {"doc_type": "research_auto", _PENDING_ACTIVATION: {"$exists": True, "$ne": None}}
    scopes = ({},) if user_id is None else (
        {"user_id": user_id},
        {"user_id": {"$ne": user_id}, f"{_PENDING_ACTIVATION}.referral.inviter_id": user_id},
    )
    for scope in scopes:
        async for doc in mongo_store.collection("surveys").iter_documents({**filters, **scope}):
            yield {"key": doc["_id"], "user_id": doc["user_id"], **doc[_PENDING_ACTIVATION]}


async def acknowledge_qualified_activation(activation_key: str) -> None:
    await mongo_store.collection("surveys").update_one(
        {"_id": activation_key, _PENDING_ACTIVATION: {"$exists": True, "$ne": None}},
        {"$set": {_PENDING_ACTIVATION: None}}, upsert=False,
    )


async def increment_auto_counter(
    redis: Redis, user_id: str, field: str, source_event_id: str | None, *,
    aliases: tuple[str, ...] = (), receipt_id: str | None = None, consent: dict[str, Any] | None = None,
    latest_fields: dict[str, Any] | None = None,
) -> None:
    storage_id = (
        await _auto_storage_id(redis, user_id) if consent is None else _storage_id_for_consent(user_id, consent)
    )
    key, meta_key = auto_hash_key(storage_id), auto_meta_key(storage_id)
    collection = mongo_store.collection("surveys")
    path = f"fields.{field}"
    names = (field, *aliases)
    while True:
        doc = await _get_or_create_auto_document(key, user_id)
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
        meta = _source_metadata(source_event_id)
        changes: dict[str, Any] = dict.fromkeys(names, count)
        metadata = doc.get("metadata") or {}
        for name, value in (latest_fields or {}).items():
            current_id = (metadata.get(name) or {}).get("source_event_id")
            if not _already_newer(current_id, source_event_id):
                changes[name] = value
        updates = {f"fields.{name}": value for name, value in changes.items()}
        updates.update({f"metadata.{name}": meta for name in changes})
        updates[f"_counter_receipts.{field}"] = (
            {"receipt_id": receipt_id, "event_id": source_event_id} if receipt_id else None
        )
        result = await collection.update_one({"_id": key, path: expected}, {"$set": updates}, upsert=False)
        if result["matched_count"]:
            break

    await _cache_fields(redis, key, meta_key, changes, meta)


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
