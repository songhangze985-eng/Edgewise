"""Publish an account's generated questions as one durable document."""
import json
import logging
from typing import Any

from pymongo.errors import PyMongoError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.document_updates import Unchanged, update_document
from app.core.index_store import index_remove_question_id
from app.core.mongo_client import MongoDocumentStore, mongo_store
from app.core.redis_client import NULL_SENTINEL
from app.core.storage_keys import USER_RESUME_QUESTIONS_SUFFIX

logger = logging.getLogger(__name__)


def _batch_key(user_id: str) -> str:
    return f"resume_question_batch:{user_id}"


async def active_resume_questions(user_id: str, *, store: MongoDocumentStore = mongo_store) -> list[dict] | None:
    batch = await store.find_by_cache_key(_batch_key(user_id))
    return batch["questions"] if batch is not None else None


async def replace_resume_questions(redis: Redis, resume: dict, questions: list[dict]) -> list[str]:
    owner = resume["user_id"]
    source = (resume["uploaded_at"], resume["id"])

    def replace(batch: dict[str, Any]):
        if batch and source <= (batch["uploaded_at"], batch["resume_id"]):
            return Unchanged(([q["id"] for q in batch["questions"]], False))
        first_batch = not batch
        batch.update(user_id=owner, uploaded_at=source[0], resume_id=source[1], questions=questions)
        return [q["id"] for q in questions], first_batch

    updated = await update_document(redis, _batch_key(owner), replace, initial={})
    ids, first_batch = updated[1]
    if first_batch:
        try:
            await remove_legacy_resume_questions(redis, owner)
        except (OSError, RedisError, PyMongoError):
            logger.warning("Migration will finish retiring old resume questions", exc_info=True)
    return ids


async def remove_legacy_resume_questions(
    redis: Redis, owner: str, *, store: MongoDocumentStore = mongo_store,
) -> None:
    """Remove standalone records after this owner's first batch has committed."""
    if await active_resume_questions(owner, store=store) is None:
        return
    index = f"user:{owner}{USER_RESUME_QUESTIONS_SUFFIX}"
    old_ids = set(await redis.smembers(index))
    collection = store.collection("questions")
    async for row in collection.iter_documents({"type": "resume_specific", "user_id": owner}):
        if qid := row.get("id"):
            old_ids.add(qid)
    for qid in old_ids:
        key = f"question:{qid}"
        row = await store.find_by_cache_key(key)
        if row is None:
            raw = await redis.get(key)
            try:
                row = json.loads(raw) if raw and raw != NULL_SENTINEL else None
            except ValueError:
                continue
        if (isinstance(row, dict) and row.get("id") == qid and row.get("user_id") == owner
                and row.get("type") == "resume_specific"):
            await index_remove_question_id(redis, qid, store=store)
            await redis.delete(key)
            await collection.delete_one({"_id": qid, "type": "resume_specific", "user_id": owner})
        await redis.srem(index, qid)
