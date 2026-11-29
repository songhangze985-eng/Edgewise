from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.document_updates import Unchanged, update_cached_document
from app.core.index_store import (
    get_all_user_ids,
    get_referral_invitee_ids,
    referral_invitees_key,
    get_user_session_ids,
    lookup_user_id_by_invite_code,
    publish_user_invite_code,
    release_user_invite_code,
    reserve_user_invite_code,
)
from app.core.redis_client import get_json, set_json
from app.research.experiment_config import session_counts_toward_activation
from app.research.pipeline import emit_server_event

REFERRAL_INCENTIVES = frozenset({"task_equity", "cash", "none"})
DEFAULT_REFERRAL_INCENTIVE = "none"


def generate_invite_code() -> str:
    return secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:8].upper()


async def ensure_user_invite_code(redis: Redis, user_data: dict[str, Any]) -> dict[str, Any]:
    if user_data.get("invite_code"):
        return user_data
    user_id = user_data["id"]
    for _ in range(8):
        code = generate_invite_code()
        if not await reserve_user_invite_code(redis, code):
            continue

        def assign(record: dict[str, Any]) -> None | Unchanged[None]:
            if record.get("invite_code"):
                return Unchanged(None)
            record["invite_code"] = code
            if record.get("referral_incentive") is None:
                record["referral_incentive"] = DEFAULT_REFERRAL_INCENTIVE
            record["updated_at"] = datetime.now(timezone.utc).isoformat()

        updated = await update_cached_document(redis, f"user:{user_id}", assign)
        if updated is None:
            await release_user_invite_code(code)
            raise HTTPException(status_code=404, detail="User not found")
        record, _, allocated = updated
        if allocated:
            await publish_user_invite_code(redis, user_id=user_id, invite_code=code)
        else:
            await release_user_invite_code(code)
        return record
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Could not allocate invite code",
    )


async def resolve_inviter_by_code(redis: Redis, invite_code: str) -> dict[str, Any] | None:
    inviter_id = await lookup_user_id_by_invite_code(redis, invite_code)
    if not inviter_id:
        return None
    inviter = await get_json(redis, f"user:{inviter_id}")
    return inviter


async def bind_referral(
    redis: Redis,
    invitee_id: str,
    invite_code: str,
) -> dict[str, Any] | None:
    async def claim(record: dict[str, Any]) -> dict[str, Any] | Unchanged[None]:
        if record.get("referred_by"):
            return Unchanged(None)
        inviter = await resolve_inviter_by_code(redis, invite_code)
        if not inviter:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid invite code")
        if inviter["id"] == invitee_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot use your own invite code")

        now = datetime.now(timezone.utc).isoformat()
        record["referred_by"] = inviter["id"]
        record["updated_at"] = now
        return {
            "inviter_id": inviter["id"],
            "invitee_id": invitee_id,
            "invite_code": inviter.get("invite_code") or invite_code.strip().upper(),
            "created_at": now,
        }

    updated = await update_cached_document(redis, f"user:{invitee_id}", claim)
    if updated is None:
        return None
    record, binding, _ = updated
    if binding is None:
        return record

    inviter_id = binding["inviter_id"]
    event_id = f"{inviter_id}:{invitee_id}"
    await set_json(redis, f"research:invite_event:{event_id}", binding)
    await redis.sadd(referral_invitees_key(inviter_id), invitee_id)
    await redis.sadd("research:invite_events:all", event_id)
    await emit_server_event(
        redis, inviter_id, "referral.bound", {"inviter_id": inviter_id, "invitee_id": invitee_id},
    )
    return record


async def build_referral_stats(redis: Redis) -> list[dict[str, Any]]:
    user_ids = await get_all_user_ids(redis)
    rows: list[dict[str, Any]] = []

    for user_id in user_ids:
        user_data = await get_json(redis, f"user:{user_id}")
        if not user_data or not user_data.get("invite_code"):
            continue
        invitee_ids = await get_referral_invitee_ids(redis, user_id)
        if not invitee_ids:
            continue

        eligible_invitees: set[str] = set()
        net_contribution = 0
        for invitee_id in invitee_ids:
            session_ids = await get_user_session_ids(redis, invitee_id)
            invitee_eligible = False
            for session_id in session_ids:
                session = await get_json(redis, f"session:{session_id}")
                if not session or session.get("status") != "completed":
                    continue
                metadata = session.get("metadata") or {}
                if session_counts_toward_activation(metadata):
                    invitee_eligible = True
                    net_contribution += 1
            if invitee_eligible:
                eligible_invitees.add(invitee_id)

        rows.append(
            {
                "inviter_id": user_id,
                "inviter_email": user_data.get("email"),
                "invite_code": user_data.get("invite_code"),
                "referral_incentive": user_data.get("referral_incentive", DEFAULT_REFERRAL_INCENTIVE),
                "assigned_invitees": len(invitee_ids),
                "eligible_practice_invitees": len(eligible_invitees),
                "net_contribution_count": net_contribution,
            }
        )

    rows.sort(key=lambda row: row["net_contribution_count"], reverse=True)
    return rows
