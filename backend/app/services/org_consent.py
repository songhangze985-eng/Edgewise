"""Read and update a member's institution sharing preferences."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict, update_cached_document
from app.core.redis_client import get_durable_json

VALID_SHARE_SCOPES = frozenset({"session", "all"})


def org_consent_key(user_id: str) -> str:
    return f"user:{user_id}:org_consent"


async def get_org_consent(redis: Redis, user_id: str) -> dict[str, Any] | None:
    return await get_durable_json(redis, org_consent_key(user_id))


async def update_org_consent(
    redis: Redis,
    user_id: str,
    *,
    share_with_mentor: bool | None = None,
    share_scope: str | None = None,
    cohort: str | None = None,
) -> dict[str, Any]:
    def change(consent: dict[str, Any]) -> None:
        if not consent:
            raise HTTPException(status_code=400, detail="尚未加入机构")
        if share_scope is not None and share_scope not in VALID_SHARE_SCOPES:
            raise HTTPException(status_code=400, detail="无效的分享范围")
        if share_with_mentor is not None:
            consent["share_with_mentor"] = bool(share_with_mentor)
        if share_scope is not None:
            consent["share_scope"] = share_scope
        if cohort is not None:
            consent["cohort"] = cohort.strip()
        consent["updated_at"] = datetime.now(timezone.utc).isoformat()

    try:
        updated = await update_cached_document(redis, org_consent_key(user_id), change)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=409, detail="机构同意正在更新") from None
    if updated is None:
        raise HTTPException(status_code=400, detail="尚未加入机构")
    return updated[0]
