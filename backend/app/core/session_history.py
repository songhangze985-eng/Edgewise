"""Read account history using the index for order and session documents for ownership."""

from collections.abc import AsyncIterator, Iterable
from typing import Any

from redis.asyncio import Redis

from app.core.index_store import get_user_session_ids, has_unique_session_index
from app.core.redis_client import get_durable_json


async def get_owned_session(
    redis: Redis, user_id: str, session_id: str, *, allow_legacy_index_owner: bool = False,
) -> dict[str, Any] | None:
    session = await get_durable_json(redis, f"session:{session_id}")
    if not session or session.get("id") != session_id:
        return None
    if session.get("user_id") == user_id:
        return session
    if allow_legacy_index_owner and session.get("user_id") is None:
        if await has_unique_session_index(user_id, session_id):
            return session
    return None


async def iter_owned_sessions(
    redis: Redis, user_id: str, *, session_ids: Iterable[str] | None = None, limit: int | None = None,
    allow_legacy_index_owner: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    if limit is not None and limit <= 0:
        return
    if session_ids is None:
        session_ids = await get_user_session_ids(redis, user_id)
    count = 0
    for session_id in session_ids:
        session = await get_owned_session(redis, user_id, session_id, allow_legacy_index_owner=allow_legacy_index_owner)
        if session is not None:
            yield session
            count += 1
            if count == limit:
                return
