from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from redis.asyncio import Redis

from app.core.document_updates import update_document
from app.core.mongo_client import mongo_store
from app.core.storage_keys import USER_ASSESSMENTS_SUFFIX


async def save_new_assessment(redis: Redis, record: dict[str, Any]) -> None:
    assessment_id = record["id"]
    await mongo_store.upsert_by_cache_key(f"assessment:{assessment_id}", record)
    await redis.zadd(
        f"user:{record['user_id']}{USER_ASSESSMENTS_SUFFIX}",
        {assessment_id: datetime.fromisoformat(record["created_at"]).timestamp()},
    )


async def update_assessment(
    redis: Redis,
    user_id: str,
    assessment_id: str,
    change: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    def apply(record):
        if record.get("user_id") != user_id:
            raise PermissionError("forbidden")
        change(record)

    updated = await update_document(redis, f"assessment:{assessment_id}", apply)
    if updated is None:
        raise KeyError("not_found")
    record, _, _ = updated
    return record
