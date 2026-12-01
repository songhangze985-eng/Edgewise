from __future__ import annotations

from typing import Any, TypeVar

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.document_updates import DocumentChange, DocumentUpdateConflict, update_cached_document
from app.core.redis_client import get_json
from app.models.schemas import SessionResponse, UserInDB
from app.services.resume_access import checked_resume_metadata

_ChangeResult = TypeVar("_ChangeResult")


async def build_session_response(redis: Redis, session: dict[str, Any]) -> SessionResponse:
    metadata = session.get("metadata") or {}
    checked = await checked_resume_metadata(redis, session.get("user_id"), metadata)
    if checked is not metadata:
        session = {**session, "metadata": checked}
    return SessionResponse.model_validate(session)


def _check_session_owner(session: dict[str, Any], user: UserInDB, *, forbidden_detail: str) -> None:
    if session.get("user_id") != user.id and not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=forbidden_detail)


async def find_accessible_session(
    redis: Redis, session_id: str, user: UserInDB, *, forbidden_detail: str
) -> dict[str, Any] | None:
    """Load a practice session after checking the owner-or-admin policy."""
    session = await get_json(redis, f"session:{session_id}")
    if session is not None:
        _check_session_owner(session, user, forbidden_detail=forbidden_detail)
    return session


async def require_accessible_session(
    redis: Redis, session_id: str, user: UserInDB, *,
    forbidden_detail: str = "You do not have access to this session",
) -> dict[str, Any]:
    session = await find_accessible_session(redis, session_id, user, forbidden_detail=forbidden_detail)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return session


async def update_session_if_present(
    redis: Redis, session_id: str, user: UserInDB, change: DocumentChange[_ChangeResult],
    *, forbidden_detail: str = "You do not have access to this session",
) -> tuple[dict[str, Any], _ChangeResult] | None:
    def apply(session):
        _check_session_owner(session, user, forbidden_detail=forbidden_detail)
        return change(session)

    key = f"session:{session_id}"
    try:
        updated = await update_cached_document(redis, key, apply)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=409, detail="Session is being updated") from None
    if updated is None:
        return None
    session, result, _ = updated
    return session, result


async def update_accessible_session(
    redis: Redis, session_id: str, user: UserInDB, change: DocumentChange[_ChangeResult],
    *, forbidden_detail: str = "You do not have access to this session",
) -> tuple[dict[str, Any], _ChangeResult]:
    updated = await update_session_if_present(redis, session_id, user, change, forbidden_detail=forbidden_detail)
    if updated is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return updated
