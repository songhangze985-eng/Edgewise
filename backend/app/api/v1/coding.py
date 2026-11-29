from __future__ import annotations

from fastapi import APIRouter, Depends, status
from redis.asyncio import Redis

from app.api.deps import get_current_user, get_redis
from app.models.schemas import (
    CodingAttemptRecord,
    CodingExplainUpdate,
    CodingSessionCreate,
    SessionResponse,
    UserInDB,
)
from app.services import coding_session

router = APIRouter(prefix="/coding", tags=["coding"])


@router.post("/sessions", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
async def create_coding_session(
    payload: CodingSessionCreate,
    current_user: UserInDB = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> SessionResponse:
    return await coding_session.create_coding_session(payload, current_user, redis)


@router.post("/sessions/{session_id}/attempts")
async def record_coding_attempt(
    session_id: str,
    payload: CodingAttemptRecord,
    current_user: UserInDB = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> dict:
    return await coding_session.record_coding_attempt(session_id, payload, current_user, redis)


@router.patch("/sessions/{session_id}/explain", response_model=SessionResponse)
async def patch_explain_transcript(
    session_id: str,
    payload: CodingExplainUpdate,
    current_user: UserInDB = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> SessionResponse:
    return await coding_session.patch_explain_transcript(session_id, payload, current_user, redis)


@router.post("/sessions/{session_id}/complete", response_model=SessionResponse)
async def complete_coding_session(
    session_id: str,
    current_user: UserInDB = Depends(get_current_user),
    redis: Redis = Depends(get_redis),
) -> SessionResponse:
    return await coding_session.complete_coding_session(session_id, current_user, redis)
