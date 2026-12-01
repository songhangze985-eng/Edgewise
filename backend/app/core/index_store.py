"""Durable Secondary Index Layer (`index_store.py`).

Ensures secondary lookup indexes (`users:all`, `user:email:{email}`, `user:invite_code:{code}`,
`user:{user_id}:sessions`, `questions:all`, `lgd_rooms:all`) are persisted in MongoDB (`system_indexes`
and primary collections) alongside Redis fast lookup structures, and transparently backfilled on Redis cache miss.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import MongoDocumentStore, key_to_collection_and_id, mongo_store

QUESTIONS_LIST_CACHE_KEY = "cache:questions:list_all"


async def _safe_sadd(redis: Redis, key: str, *values: str) -> None:
    if values and hasattr(redis, "sadd"):
        await redis.sadd(key, *values)


async def _safe_srem(redis: Redis, key: str, *values: str) -> None:
    if values and hasattr(redis, "srem"):
        await redis.srem(key, *values)


async def index_user_registration(
    redis: Redis,
    *,
    user_id: str,
    email: str,
) -> None:
    normalized_email = (email or "").strip().lower()
    if normalized_email:
        await redis.set(f"user:email:{normalized_email}", user_id)
        await mongo_store.upsert_by_cache_key(
            f"user:email:{normalized_email}",
            {"email": normalized_email, "user_id": user_id},
        )
    await _safe_sadd(redis, "users:all", user_id)
    await mongo_store.update_nested_fields(
        "users:all",
        nested_attr="members",
        updates={user_id: True},
    )


def _invite_code_key(invite_code: str) -> str:
    return f"user:invite_code:{invite_code}"


async def reserve_user_invite_code(redis: Redis, invite_code: str) -> bool:
    """Claim a normalized code while keeping it private until the account write."""
    if not invite_code or await lookup_user_id_by_invite_code(redis, invite_code):
        return False
    key = _invite_code_key(invite_code)
    collection, document_id = key_to_collection_and_id(key)
    return await mongo_store.collection(collection).insert_if_absent(document_id, {
        "_cache_key": key, "_collection": collection, "invite_code": invite_code,
    })


async def release_user_invite_code(invite_code: str) -> None:
    collection, document_id = key_to_collection_and_id(_invite_code_key(invite_code))
    await mongo_store.collection(collection).delete_one({"_id": document_id, "user_id": {"$exists": False}})


async def publish_user_invite_code(redis: Redis, *, user_id: str, invite_code: str) -> None:
    key = _invite_code_key(invite_code)
    await mongo_store.upsert_by_cache_key(
        key,
        {"invite_code": invite_code, "user_id": user_id},
    )
    await redis.set(key, user_id)


async def lookup_user_id_by_email(redis: Redis, email: str) -> str | None:
    normalized = (email or "").strip().lower()
    if not normalized:
        return None
    cached_uid = await redis.get(f"user:email:{normalized}")
    if cached_uid:
        return cached_uid

    idx_doc = await mongo_store.find_by_cache_key(f"user:email:{normalized}")
    uid = (idx_doc or {}).get("user_id")
    if not uid:
        user_doc = await mongo_store.find_user_by_email(normalized)
        uid = (user_doc or {}).get("id")
    if uid:
        await redis.set(f"user:email:{normalized}", uid)
        await _safe_sadd(redis, "users:all", uid)
        return str(uid)
    return None


async def lookup_user_id_by_invite_code(redis: Redis, invite_code: str) -> str | None:
    normalized = (invite_code or "").strip().upper()
    if not normalized:
        return None
    key = _invite_code_key(normalized)
    cached_uid = await redis.get(key)
    if cached_uid:
        return cached_uid

    idx_doc = await mongo_store.find_by_cache_key(key)
    uid = (idx_doc or {}).get("user_id")
    if not uid:
        user_doc = await mongo_store.find_user_by_invite_code(normalized)
        uid = (user_doc or {}).get("id")
    if uid:
        await redis.set(key, uid)
        return str(uid)
    return None


def referral_invitees_key(user_id: str) -> str:
    return f"research:inviter:{user_id}:invitees"


async def _stored_account_ids(*, referred_by: str | None = None) -> AsyncIterator[str]:
    filters: dict[str, Any] = {"id": {"$exists": True}}
    if referred_by is not None:
        filters["referred_by"] = referred_by
    async for row in mongo_store.collection("users").iter_documents(filters, fields=("_id", "id")):
        uid = row.get("id")
        if uid and row["_id"] == f"user:{uid}":
            yield str(uid)


async def get_referral_invitee_ids(redis: Redis, user_id: str) -> set[str]:
    key = referral_invitees_key(user_id)
    cached = set(await redis.smembers(key))
    recovered = {uid async for uid in _stored_account_ids(referred_by=user_id)}
    missing = recovered - cached
    if missing:
        await redis.sadd(key, *missing)
    return cached | recovered


async def get_all_user_ids(redis: Redis) -> list[str]:
    members = set(await redis.smembers("users:all")) if hasattr(redis, "smembers") else set()
    # Merge the durable index even when Redis contains only a partially restored set.
    idx_doc = await mongo_store.find_by_cache_key("users:all")
    recovered: set[str] = set((idx_doc or {}).get("members", {}).keys())
    async for uid in _stored_account_ids():
        recovered.add(uid)
    missing = recovered - members
    if missing:
        await _safe_sadd(redis, "users:all", *sorted(missing))
    return sorted(members | recovered)


async def index_add_user_session(
    redis: Redis,
    user_id: str,
    session_id: str,
    score_ts: float,
) -> None:
    if hasattr(redis, "zadd"):
        await redis.zadd(f"user:{user_id}:sessions", {session_id: float(score_ts)})
    await mongo_store.update_nested_fields(
        f"user:{user_id}:sessions",
        nested_attr="scores",
        updates={session_id: float(score_ts)},
        base_fields={"user_id": user_id},
    )


async def has_unique_session_index(user_id: str, session_id: str) -> bool:
    """Confirm a historical export's owner when only the durable score index names the session."""
    if "." in session_id or session_id.startswith("$"):
        return False
    collection, expected_id = key_to_collection_and_id(f"user:{user_id}:sessions")
    claims = mongo_store.collection(collection).iter_documents(
        {f"scores.{session_id}": {"$exists": True}}, fields=("_id", "user_id"),
    )
    found = False
    async for claim in claims:
        if claim["_id"] != expected_id or claim.get("user_id") != user_id:
            return False
        found = True
    return found


def _session_sort_timestamp(doc: dict[str, Any]) -> float:
    raw_ts = doc.get("created_at") or doc.get("updated_at")
    if raw_ts:
        try:
            return datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    return 0.0


async def get_user_session_ids(
    redis: Redis,
    user_id: str,
    *,
    start: int = 0,
    stop: int = -1,
) -> list[str]:
    key = f"user:{user_id}:sessions"
    cached_scores: dict[str, float] = {}
    if hasattr(redis, "zrevrange"):
        cached_pairs = await redis.zrevrange(key, 0, -1, withscores=True)
        cached_scores = {str(sid): float(score) for sid, score in cached_pairs}
    scores_map = cached_scores.copy()

    # Merge the durable index even if Redis has already been partially restored.
    idx_doc = await mongo_store.find_by_cache_key(key)
    raw_scores = (idx_doc or {}).get("scores") or {}
    for sid, sc in raw_scores.items():
        try:
            scores_map[str(sid)] = float(sc)
        except (TypeError, ValueError):
            pass

    fields = ("_id", "id", "created_at", "updated_at")
    async for doc in mongo_store.collection("sessions").iter_documents(
        {"user_id": user_id, "id": {"$exists": True}}, fields=fields,
    ):
        sid = doc.get("id")
        if sid and doc["_id"] == f"session:{sid}" and (not raw_scores or sid not in scores_map):
            scores_map[sid] = _session_sort_timestamp(doc)

    changed = {sid: score for sid, score in scores_map.items() if cached_scores.get(sid) != score}
    if changed and hasattr(redis, "zadd"):
        await redis.zadd(key, changed)

    ordered = [sid for sid, _ in sorted(scores_map.items(), key=lambda item: (item[1], item[0]), reverse=True)]
    if stop == -1:
        return ordered[start:]
    return ordered[start : stop + 1]


async def index_add_question_id(redis: Redis, question_id: str) -> None:
    await _safe_sadd(redis, "questions:all", question_id)
    await redis.delete(QUESTIONS_LIST_CACHE_KEY)
    await mongo_store.update_nested_fields(
        "questions:all",
        nested_attr="members",
        updates={question_id: True},
    )


async def index_remove_question_id(
    redis: Redis, question_id: str, *, store: MongoDocumentStore = mongo_store,
) -> None:
    await _safe_srem(redis, "questions:all", question_id)
    await redis.delete(QUESTIONS_LIST_CACHE_KEY)
    collection, document_id = key_to_collection_and_id("questions:all")
    await store.collection(collection).update_one(
        {"_id": document_id}, {"$unset": {f"members.{question_id}": ""}}, upsert=False,
    )


async def get_all_question_ids(redis: Redis) -> list[str]:
    ids = set(await redis.smembers("questions:all")) if hasattr(redis, "smembers") else set()
    idx_doc = await mongo_store.find_by_cache_key("questions:all")
    recovered: set[str] = set((idx_doc or {}).get("members", {}).keys())
    if not recovered and not ids:
        docs = await mongo_store.list_collection_docs("questions")
        for d in docs:
            if d.get("id"):
                recovered.add(str(d["id"]))
    missing = recovered - ids
    if missing:
        await _safe_sadd(redis, "questions:all", *sorted(missing))
    return sorted(ids | recovered)


async def index_add_lgd_room_id(redis: Redis, room_id: str) -> None:
    await _safe_sadd(redis, "lgd_rooms:all", room_id)
    await mongo_store.update_nested_fields(
        "lgd_rooms:all",
        nested_attr="members",
        updates={room_id: True},
    )


async def get_all_lgd_room_ids(redis: Redis) -> list[str]:
    ids = set(await redis.smembers("lgd_rooms:all")) if hasattr(redis, "smembers") else set()
    if ids:
        return list(ids)

    idx_doc = await mongo_store.find_by_cache_key("lgd_rooms:all")
    recovered: set[str] = set((idx_doc or {}).get("members", {}).keys())
    if not recovered:
        docs = await mongo_store.list_collection_docs("lgd_rooms")
        for d in docs:
            # Exclude lgd_memory docs (which have memory_enabled/last_topic rather than participants/phases)
            if d.get("id") and "phases" in d:
                recovered.add(str(d["id"]))
    if recovered:
        await _safe_sadd(redis, "lgd_rooms:all", *sorted(recovered))
    return list(recovered)
