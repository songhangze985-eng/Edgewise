"""Remove transient questionnaire data for consent cycles that have ended."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.asyncio import Redis

from app.core.mongo_client import MongoDocumentStore, mongo_store
from app.research.keys import (
    SURVEY_STATE_CYCLE_FIELD,
    SURVEY_TRANSIENT_KINDS,
    consent_cycle_user_id,
    survey_storage_id,
    survey_transient_doc_key,
    survey_transient_redis_key,
    survey_transient_redis_parts,
)

logger = logging.getLogger(__name__)


async def clear_survey_on_withdraw(
    redis: Redis, storage_id: str, *, store: MongoDocumentStore = mongo_store,
) -> None:
    # Delete the cache first so an interrupted cleanup can still find durable rows.
    await redis.delete(*(survey_transient_redis_key(storage_id, kind) for kind in SURVEY_TRANSIENT_KINDS))
    for kind in SURVEY_TRANSIENT_KINDS:
        await store.delete_by_cache_key(survey_transient_doc_key(storage_id, kind))


async def clear_retired_survey_scope(
    redis: Redis, storage_id: str, *, store: MongoDocumentStore = mongo_store,
) -> bool:
    user_id = consent_cycle_user_id(storage_id)
    user = await store.find_by_cache_key(f"user:{user_id}") or {}
    consent = user.get("research_consent") or {}
    retired = bool(consent.get("withdrawn_at")) or (
        bool(user.get(SURVEY_STATE_CYCLE_FIELD)) and survey_storage_id(user_id, user) != storage_id
    )
    if retired:
        await clear_survey_on_withdraw(redis, storage_id, store=store)
    return retired


@asynccontextmanager
async def finish_survey_scope_write(
    redis: Redis, storage_id: str, *, store: MongoDocumentStore = mongo_store,
) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await clear_retired_survey_scope(redis, storage_id, store=store)


async def clear_retired_survey_scopes(redis: Redis, user_id: str | None = None) -> None:
    filters = {"doc_type": {"$in": [None, *(f"survey_{kind}" for kind in SURVEY_TRANSIENT_KINDS)]}}
    if user_id is not None:
        filters["user_id"] = user_id
    scopes = set()
    async for doc in mongo_store.collection("surveys").iter_documents(filters):
        prefix, _, suffix = str(doc["_id"]).partition(":")
        kind, _, storage_id = suffix.partition(":")
        if prefix == "survey" and kind in SURVEY_TRANSIENT_KINDS and storage_id:
            scopes.add(storage_id)
    pattern = f"research:survey:{user_id}:*" if user_id is not None else "research:survey:*"
    async for key in redis.scan_iter(match=pattern):
        parts = survey_transient_redis_parts(key)
        if parts and (user_id is None or consent_cycle_user_id(parts[0]) == user_id):
            scopes.add(parts[0])
    for storage_id in scopes:
        if user_id is not None and consent_cycle_user_id(storage_id) != user_id:
            continue
        try:
            await clear_retired_survey_scope(redis, storage_id)
        except Exception:
            logger.exception("Could not clear retired questionnaire data for %s", storage_id)
