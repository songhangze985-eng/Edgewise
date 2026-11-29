from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.redis_client import get_json
from app.models.schemas import UserInDB


async def find_accessible_session(
    redis: Redis, session_id: str, user: UserInDB, *, forbidden_detail: str
) -> dict[str, Any] | None:
    """Load a practice session after checking the owner-or-admin policy."""
    session = await get_json(redis, f"session:{session_id}")
    if session is not None and session.get("user_id") != user.id and not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=forbidden_detail)
    return session


async def require_accessible_session(
    redis: Redis, session_id: str, user: UserInDB, *,
    forbidden_detail: str = "You do not have access to this session",
) -> dict[str, Any]:
    session = await find_accessible_session(redis, session_id, user, forbidden_detail=forbidden_detail)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return session
