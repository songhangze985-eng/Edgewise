"""Idempotent Redis -> MongoDB Data & Index Migration Engine (`migration.py`).

Fixes the legacy split-brain / expiration risk:
  - Scans all existing Redis keys (via non-blocking `SCAN`) at startup or via Admin API / CLI
  - Migrates pre-existing JSON documents (`user:*`, `question:*`, `session:*`, `lgd_room:*`, `resume:*`, etc.)
    into MongoDB so applying Redis cache TTLs never causes legacy records to disappear.
  - Migrates all critical secondary indexes (`users:all`, `user:email:*`, `user:invite_code:*`,
    `user:*:sessions`, `questions:all`, `lgd_rooms:all`) and survey/research structures
    (`research:survey:{storage_id}` and its `:state`, `:queue`, and `:shown` keys).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

from redis.asyncio import Redis

from app.core.job_store import job_records
from app.core.mongo_client import MongoDocumentStore, close_mongo, init_mongo, mongo_store
from app.core.redis_client import NULL_SENTINEL, close_redis, init_redis
from app.core.resume_question_store import remove_legacy_resume_questions
from app.core.schedule_store import schedule_records
from app.core.story_store import import_legacy_story, story_records
from app.core.storage_keys import (
    EXPERIENCE_KEY_PREFIX, RESUME_KEY_PREFIX, USER_RESUME_QUESTIONS_SUFFIX, is_redis_only_user_key, is_user_mongo_index_key,
)
from app.research.events import research_event_document
from app.research.keys import (
    consent_cycle_user_id, survey_answers_key, survey_transient_doc_key, survey_transient_redis_parts,
)
from app.research.survey_retirement import clear_retired_survey_scope, finish_survey_scope_write

logger = logging.getLogger("edgewise.migration")

_ACCOUNT_HASH_STORES = {records.prefix: records for records in (job_records, schedule_records)}

_SKIP_PREFIXES = (
    "cache:",
    "rl:",
    "token:blacklist:",
    "lgd:lock:",
    "research:admin_stats:",
)

_JSON_DOC_PREFIXES = (
    "user:",
    "question:",
    "session:",
    "lgd_room:",
    "lgd_memory:",
    "lgd_report:",
    RESUME_KEY_PREFIX,
    "assessment:",
    EXPERIENCE_KEY_PREFIX,
    "series:",
    "org:",
    "research:posttest:",
    "research:blind:",
    "research:invite_event:",
    "memory:conv:",
)

def _is_primary_json_doc_key(key: str) -> bool:
    if key.startswith(_SKIP_PREFIXES):
        return False
    if key == "series:all":
        return False
    if key.startswith(("user:email:", "user:invite_code:", "org:invite_code:")):
        return False
    if is_redis_only_user_key(key) or is_user_mongo_index_key(key):
        return False
    if key.startswith("org:") and (":workshops" in key or ":members" in key or ":mentors" in key or ":workshop:" in key):
        return False
    return key.startswith(_JSON_DOC_PREFIXES)


def _parse_json_or_raw(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return raw


async def _import_missing_survey_fields(
    store: MongoDocumentStore, key: str, user_id: str, doc_type: str, fields: dict[str, Any],
    *, nested_attr: str = "fields",
) -> bool:
    if not fields:
        return False
    collection = store.collection("surveys")
    await collection.insert_if_absent(key, {
        "_cache_key": key, "_collection": "surveys", "user_id": user_id, "doc_type": doc_type,
    })
    imported = False
    for field, value in fields.items():
        path = f"{nested_attr}.{field}"
        result = await collection.update_one(
            {"_id": key, path: {"$exists": False}}, {"$set": {path: value}}, upsert=False,
        )
        imported = imported or bool(result["matched_count"])
    return imported


async def _migrate_survey_transient(
    redis: Redis, store: MongoDocumentStore, redis_key: str, storage_id: str, kind: str,
) -> bool:
    key = survey_transient_doc_key(storage_id, kind)
    user_id = consent_cycle_user_id(storage_id)
    doc_type = f"survey_{kind}"
    if kind == "state":
        raw_hash = await redis.hgetall(redis_key)
        return await _import_missing_survey_fields(
            store, key, user_id, doc_type, {field: _parse_json_or_raw(raw) for field, raw in raw_hash.items()},
        )

    pairs = await redis.zrange(redis_key, 0, -1, withscores=True)
    if not pairs:
        return False
    if kind == "shown":
        items = {}
        for item_id, score in pairs:
            field = str(item_id)
            if not field or field.startswith("$") or "." in field or "\x00" in field:
                logger.warning("Skipping invalid survey shown item key %r for user %s", field, user_id)
                continue
            items[field] = float(score)
        return await _import_missing_survey_fields(store, key, user_id, doc_type, items, nested_attr="items")

    payload = {
        "_cache_key": key, "_collection": "surveys", "user_id": user_id,
        "doc_type": doc_type, "items": {str(item_id): float(score) for item_id, score in pairs},
    }
    collection = store.collection("surveys")
    if await collection.insert_if_absent(key, payload):
        return True
    # Once MongoDB versions these snapshots, legacy Redis is only a fallback.
    result = await collection.update_one(
        {"_id": key, "queue_version": None}, {"$set": payload}, upsert=False,
    )
    return bool(result["matched_count"])


async def _scan_all_keys(redis: Redis) -> list[str]:
    if hasattr(redis, "scan"):
        keys: list[str] = []
        cursor: int | str = 0
        while True:
            cursor, batch = await redis.scan(cursor=cursor, count=200)
            keys.extend(str(k) for k in batch)
            if int(cursor) == 0:
                break
        return keys

    # Support test doubles without .scan()
    collected: set[str] = set()
    for attr in ("data", "hashes", "zsets", "sets", "lists", "streams"):
        store_map = getattr(redis, attr, None)
        if isinstance(store_map, dict):
            collected.update(str(k) for k in store_map.keys())
    return sorted(collected)


async def _migrate_json_doc_key(redis: Redis, store: MongoDocumentStore, key: str, stats: dict[str, int]) -> None:
    raw = await redis.get(key)
    if not raw or raw == NULL_SENTINEL:
        return
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(parsed, dict):
        return

    existing = await store.find_by_cache_key(key)
    if existing is None:
        await store.upsert_by_cache_key(key, parsed)
        stats["migrated_docs"] += 1
    else:
        redis_ts = str(parsed.get("updated_at") or "")
        mongo_ts = str(existing.get("updated_at") or "")
        if redis_ts and redis_ts > mongo_ts:
            await store.upsert_by_cache_key(key, parsed)
            stats["migrated_docs"] += 1
        else:
            stats["skipped_existing"] += 1


async def migrate_redis_to_mongo(
    redis: Redis,
    store: MongoDocumentStore | None = None,
) -> dict[str, Any]:
    """Scan Redis keys and idempotently persist any un-migrated documents and indexes into MongoDB."""
    target_store = store or mongo_store
    stats: dict[str, int] = {
        "scanned_keys": 0,
        "migrated_docs": 0,
        "migrated_indexes": 0,
        "migrated_surveys": 0,
        "migrated_events": 0,
        "skipped_existing": 0,
        "errors": 0,
    }

    keys = await _scan_all_keys(redis)
    stats["scanned_keys"] = len(keys)
    # Import account records before evaluating whether their survey scopes are retired.
    keys.sort(key=lambda key: survey_transient_redis_parts(key) is not None)

    for key in keys:
        try:
            namespace, separator, _ = key.partition(":")
            records = _ACCOUNT_HASH_STORES.get(namespace + separator)
            if records is not None:
                stats["migrated_docs"] += int(await records.import_legacy(redis, target_store, key))
                continue
            if key.startswith(story_records.prefix):
                stats["migrated_docs"] += int(await import_legacy_story(redis, target_store, key))
                continue
            if key.startswith("user:") and key.removeprefix("user:").endswith(story_records.legacy_index_suffix):
                owner = key.removeprefix("user:").removesuffix(story_records.legacy_index_suffix)
                for story_id in await redis.smembers(key):
                    imported = await import_legacy_story(redis, target_store, story_records.key(story_id), indexed_owner=owner)
                    stats["migrated_docs"] += int(imported)
                continue
            if key == "research:blind_review:pool":
                for payload in await redis.smembers(key):
                    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                    doc_key = f"research:blind:pool:{digest}"
                    if await target_store.find_by_cache_key(doc_key) is None:
                        record = {"doc_type": "blind_review_pool", "payload": payload, "status": "pending"}
                        try:
                            item = json.loads(payload)
                        except (TypeError, ValueError):
                            continue
                        if isinstance(item, dict) and item.get("posttest_session_id"):
                            # Redis holds only the queue payload, without submitted reviews.
                            continue
                        await target_store.upsert_by_cache_key(doc_key, record)
                        stats["migrated_surveys"] += 1
                continue
            if _is_primary_json_doc_key(key):
                await _migrate_json_doc_key(redis, target_store, key, stats)
                continue

            if key.startswith("user:email:"):
                uid = await redis.get(key)
                if uid:
                    email = key.split("user:email:", 1)[1]
                    await target_store.upsert_by_cache_key(key, {"email": email, "user_id": str(uid)})
                    stats["migrated_indexes"] += 1
                continue

            if key.startswith("user:invite_code:"):
                uid = await redis.get(key)
                if uid:
                    code = key.split("user:invite_code:", 1)[1]
                    await target_store.upsert_by_cache_key(key, {"invite_code": code, "user_id": str(uid)})
                    stats["migrated_indexes"] += 1
                continue

            if hasattr(redis, "smembers") and (
                key in ("users:all", "questions:all", "lgd_rooms:all", "series:all")
                or (key.startswith("user:") and key.endswith(":org_mentor_sessions"))
            ):
                members = await redis.smembers(key)
                if members:
                    await target_store.update_nested_fields(
                        key,
                        nested_attr="members",
                        updates={str(m): True for m in members},
                    )
                    stats["migrated_indexes"] += 1
                continue

            if key.startswith("user:") and key.endswith(":sessions") and hasattr(redis, "zrange"):
                user_id = key[len("user:") : -len(":sessions")]
                pairs = await redis.zrange(key, 0, -1, withscores=True)
                if pairs:
                    await target_store.update_nested_fields(
                        key,
                        nested_attr="scores",
                        updates={str(sid): float(score) for sid, score in pairs},
                        base_fields={"user_id": user_id},
                    )
                    stats["migrated_indexes"] += 1
                continue

            transient = survey_transient_redis_parts(key)
            if transient:
                storage_id, kind = transient
                if not await clear_retired_survey_scope(redis, storage_id, store=target_store):
                    async with finish_survey_scope_write(redis, storage_id, store=target_store):
                        imported = await _migrate_survey_transient(redis, target_store, key, storage_id, kind)
                        stats["migrated_surveys"] += int(imported)
                continue

            if key.startswith("research:survey:") and hasattr(redis, "hgetall"):
                storage_id = key.split("research:survey:", 1)[1]
                answers = {}
                for item_id, raw in (await redis.hgetall(key)).items():
                    answer = _parse_json_or_raw(raw)
                    if isinstance(answer, dict):
                        answers[item_id] = answer
                imported = await _import_missing_survey_fields(
                    target_store, survey_answers_key(storage_id), consent_cycle_user_id(storage_id),
                    "survey_answers", answers, nested_attr="answers",
                )
                stats["migrated_surveys"] += int(imported)
                continue

            if key.startswith("research:auto:") and hasattr(redis, "hgetall"):
                user_id = key.split("research:auto:", 1)[1]
                is_meta = user_id.endswith(":meta")
                if is_meta:
                    user_id = user_id[:-len(":meta")]
                user_id = consent_cycle_user_id(user_id)
                raw_hash = await redis.hgetall(key)
                if raw_hash:
                    doc_type = "research_auto_meta" if is_meta else "research_auto"
                    imported = await _import_missing_survey_fields(
                        target_store, key, user_id, doc_type,
                        {field: _parse_json_or_raw(raw) for field, raw in raw_hash.items()},
                    )
                    stats["migrated_surveys"] += int(imported)
                continue

            if key.startswith("research:event:") and hasattr(redis, "xrange"):
                user_id = key.split("research:event:", 1)[1]
                start = "-"
                while True:
                    entries = await redis.xrange(key, min=start, max="+", count=1000)
                    if not entries:
                        break
                    ev_col = target_store.collection("research_events")
                    for entry_id, fields in entries:
                        doc_id = f"{user_id}:{entry_id}"
                        if await ev_col.find_one({"_id": doc_id}) is None:
                            props = _parse_json_or_raw(fields.get("props") or "{}")
                            await ev_col.insert_one(research_event_document(
                                user_id, fields.get("event"), props if isinstance(props, dict) else {},
                                entry_id, fields.get("ts"), fields.get("append_consent_cycle"),
                                append_receipt=fields.get("append_receipt"),
                            ))
                            stats["migrated_events"] += 1
                    if len(entries) < 1000:
                        break
                    start = f"({entries[-1][0]}"
        except Exception as exc:
            stats["errors"] += 1
            logger.warning("Migration skipped key `%s` due to error: %s", key, exc)

    # Old Redis backups may import standalone questions after the account switched to a batch.
    owners = {
        key.removeprefix("user:").removesuffix(USER_RESUME_QUESTIONS_SUFFIX) for key in keys
        if key.startswith("user:") and key.endswith(USER_RESUME_QUESTIONS_SUFFIX)
    }
    async for question in target_store.collection("questions").iter_documents({"type": "resume_specific"}):
        if owner := question.get("user_id"):
            owners.add(owner)
    for owner in owners:
        try:
            await remove_legacy_resume_questions(redis, owner, store=target_store)
        except Exception as exc:
            stats["errors"] += 1
            logger.warning("Migration skipped retired resume questions for %s: %s", owner, exc)

    logger.info("Redis->MongoDB migration summary: %s", stats)
    return stats


async def _cli_main() -> None:
    store = await init_mongo()
    redis = await init_redis()
    try:
        report = await migrate_redis_to_mongo(redis, store)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        await close_redis()
        await close_mongo()


if __name__ == "__main__":
    asyncio.run(_cli_main())
